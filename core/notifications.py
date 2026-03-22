"""
Notification services with robust template rendering and logging.
"""
import json
import time
import hmac
import base64
import hashlib
import urllib.parse
import requests
import string
import logging
from django.utils import timezone

logger = logging.getLogger(__name__)

class SafeFormatter(string.Formatter):
    """支持缺失变量自动补全且不畏惧格式化代码的格式化器"""
    def get_value(self, key, args, kwargs):
        if isinstance(key, str):
            if key in kwargs:
                return kwargs[key]
            return f"[{key}缺失]"
        return super().get_value(key, args, kwargs)

    def format_field(self, value, format_spec):
        try:
            return super().format_field(value, format_spec)
        except (ValueError, TypeError):
            # 如果格式化失败（例如尝试对字符串 "[total缺失]" 执行 .0f）
            return str(value)

def dingtalk_sign(secret):
    timestamp = str(round(time.time() * 1000))
    secret_enc = secret.encode('utf-8')
    string_to_sign = '{}\n{}'.format(timestamp, secret)
    string_to_sign_enc = string_to_sign.encode('utf-8')
    hmac_code = hmac.new(secret_enc, string_to_sign_enc, digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
    return timestamp, sign

def send_dingtalk_message(text, config):
    if not config.webhook:
        raise Exception("钉钉 Webhook 未配置")
    timestamp, sign = dingtalk_sign(config.secret)
    url = f"{config.webhook}&timestamp={timestamp}&sign={sign}"
    payload = {"msgtype": "text", "text": {"content": text}}
    response = requests.post(url, json=payload, timeout=30)
    result = response.json()
    if result.get("errcode") != 0:
        raise Exception(f"钉钉报错: {result.get('errmsg')}")
    return result

def send_telegram_message(text, config):
    if not config.bot_token or not config.chat_id:
        raise Exception("Telegram 配置不完整")
    url = f"https://api.telegram.org/bot{config.bot_token}/sendMessage"
    chunk_size = 4000
    last_res = None
    for i in range(0, len(text), chunk_size):
        chunk = text[i:i+chunk_size]
        response = requests.post(url, data={"chat_id": config.chat_id, "text": chunk}, timeout=30)
        last_res = response.json()
        if not last_res.get("ok"):
            raise Exception(f"TG报错: {last_res.get('description')}")
    return last_res

def send_notification(text, channel=None, event_type=None):
    """统一发送入口"""
    from .models import NotificationConfig
    configs = NotificationConfig.objects.filter(is_active=True)
    if channel:
        configs = configs.filter(channel=channel)
    
    if event_type:
        mapping = {
            'admin_login': 'notify_admin_login',
            'clerk_login': 'notify_clerk_login',
            'correction': 'notify_correction',
            'purchase': 'notify_purchase'
        }
        field = mapping.get(event_type)
        if field:
            configs = configs.filter(**{field: True})

    if not configs.exists():
        logger.warning(f"没有找到匹配的活跃通知配置 (event: {event_type})")
        return []

    results = []
    for config in configs:
        try:
            if config.channel == 'telegram':
                res = send_telegram_message(text, config)
            elif config.channel == 'dingtalk':
                res = send_dingtalk_message(text, config)
            else: continue
            logger.info(f"通知发送成功 [{config.channel}]")
            results.append({"channel": config.channel, "status": "success"})
        except Exception as e:
            logger.error(f"通知发送失败 [{config.channel}]: {e}")
            results.append({"channel": config.channel, "status": "error", "error": str(e)})
    return results

def render_template(code, default_text, **kwargs):
    """稳健的模板渲染"""
    if 'now_str' not in kwargs:
        kwargs['now_str'] = timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')
    
    try:
        from .models import NotificationTemplate
        template = NotificationTemplate.objects.get(code=code)
        return SafeFormatter().format(template.content, **kwargs)
    except Exception as e:
        # 即使数据库读取失败，也要尝试渲染默认文案
        try:
            return SafeFormatter().format(default_text, **kwargs)
        except:
            return default_text
