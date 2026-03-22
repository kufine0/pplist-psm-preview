import logging
from django.contrib.auth.signals import user_logged_in
from django.dispatch import receiver
from django.utils import timezone
from .notifications import send_notification, render_template

logger = logging.getLogger(__name__)

def get_client_ip(request):
    if not request:
        return "Unknown"
    try:
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
        if x_forwarded_for:
            ip = x_forwarded_for.split(',')[0]
        else:
            ip = request.META.get('REMOTE_ADDR')
        return ip
    except:
        return "Unknown"

@receiver(user_logged_in)
def on_user_login(sender, request, user, **kwargs):
    """
    统一处理管理员登录成功的通知逻辑
    """
    try:
        # 只处理超级管理员或职员后台登录
        if not user.is_authenticated:
            return

        now_str = timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')
        ip = get_client_ip(request)
        
        status = "超级管理员" if user.is_superuser else "普通后台职员"
        msg = render_template(
            "admin_login",
            "🛡️ 管理员登录提醒\n用户: {user_name}\n时间: {now_str}\nIP: {ip}\n状态: {status}",
            user_name=user.username, now_str=now_str, ip=ip, status=status
        )
        send_notification(msg, event_type='admin_login')
            
    except Exception as e:
        # 信号处理器绝不能报错，否则会阻止登录
        logger.error(f"登录通知信号执行失败: {e}")
