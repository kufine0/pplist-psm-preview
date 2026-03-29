import json
import hashlib
import time
import os
import requests
import logging
from datetime import datetime, timedelta
from django.core.cache import cache
from django.utils import timezone
from .models import Store

logger = logging.getLogger(__name__)

# 配置常量
BASE_URL = "https://area47-win.pospal.cn:443"
INVENTORY_CACHE_TTL = 43200  # 12小时
from django.conf import settings
PSM_CACHE_FILE = settings.PSM_CACHE_FILE
GLOBAL_DAILY_LIMIT = 300
CLERK_DAILY_LIMIT = 50

class APIResponse:
    """标准 API 响应封装"""
    def __init__(self, status="error", data=None, messages=None):
        self.status = status  # "success" or "error"
        self.data = data
        self.messages = messages or []

    def is_success(self):
        return self.status == "success"

class QuotaManager:
    """全局 API 配额管理器 (Redis 驱动)"""
    @staticmethod
    def _get_key(store_id, action="global"):
        today = timezone.localdate().strftime("%Y-%m-%d")
        return f"quota:{action}:{store_id}:{today}"

    @staticmethod
    def check_and_inc(store_id, action="global", limit=GLOBAL_DAILY_LIMIT):
        key = QuotaManager._get_key(store_id, action)
        current = cache.get(key, 0)
        if current >= limit:
            logger.warning(f"[Quota] Store {store_id} action {action} exceeded limit: {current}/{limit}")
            return False, current
        
        new_count = current + 1
        cache.set(key, new_count, timeout=172800)  # 48小时过期
        return True, new_count

    @staticmethod
    def get_usage(store_id, action="global"):
        return cache.get(QuotaManager._get_key(store_id, action), 0)

class PospalClient:
    """银豹 API 核心客户端"""
    def __init__(self, store):
        self.store = store

    def _get_signature(self, payload_json):
        return hashlib.md5((self.store.app_key + payload_json).encode('utf-8')).hexdigest().upper()

    def _build_headers(self, payload_json):
        return {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "openApi",
            "time-stamp": str(int(time.time() * 1000)),
            "data-signature": self._get_signature(payload_json)
        }

    def _stringify_uids(self, data):
        """递归遍历数据，将所有名为 uid 的字段转换为字符串"""
        if isinstance(data, list):
            for item in data:
                self._stringify_uids(item)
        elif isinstance(data, dict):
            for key, value in data.items():
                if key == 'uid' and value is not None:
                    data[key] = str(value)
                elif isinstance(value, (dict, list)):
                    self._stringify_uids(value)
        return data

    def request(self, endpoint, payload, use_quota=True, quota_action="global", quota_limit=GLOBAL_DAILY_LIMIT):
        """发送 API 请求"""
        if use_quota:
            allowed, count = QuotaManager.check_and_inc(self.store.id, quota_action, quota_limit)
            if not allowed:
                return APIResponse(messages=[f"今日 API 调用额度已满 ({count}/{quota_limit})"])

        url = f"{BASE_URL}{endpoint}"
        payload_json = json.dumps(payload, separators=(',', ':'), ensure_ascii=False)
        headers = self._build_headers(payload_json)

        try:
            logger.info(f"[{self.store.name}] API Request: {endpoint} Payload: {payload_json}")
            response = requests.post(url, headers=headers, data=payload_json.encode('utf-8'), timeout=30)
            res_json = response.json()
            logger.info(f"[{self.store.name}] API Response: {res_json}")
            
            # 转换 UID (在原对象上修改)
            self._stringify_uids(res_json)

            if isinstance(res_json, dict):
                if res_json.get("status") == "success":
                    return APIResponse("success", res_json.get("data"))
                else:
                    msg = res_json.get("messages", ["未知错误"])
                    logger.error(f"[{self.store.name}] API Error: {msg}")
                    return APIResponse("error", messages=msg)
            else:
                return APIResponse("error", messages=["非预期的 API 响应格式"])
        except Exception as e:
            logger.error(f"[{self.store.name}] Network Error: {e}")
            return APIResponse("error", messages=[str(e)])

    def fetch_pages(self, endpoint, base_payload):
        """处理分页请求"""
        all_results = []
        post_back_parameter = None

        while True:
            payload = {**base_payload}
            if post_back_parameter:
                payload["postBackParameter"] = post_back_parameter
            
            resp = self.request(endpoint, payload)
            if not resp.is_success():
                raise Exception(f"分页查询失败: {resp.messages}")

            data = resp.data or {}
            result = data.get("result", [])
            all_results.extend(result)

            post_back_parameter = data.get("postBackParameter")
            if not post_back_parameter or not result:
                break
        
        return all_results

def get_all_stores():
    return Store.objects.filter(is_active=True)

def get_inventory(store, use_cache=True):
    """获取库存（优先从 Redis 获取，其次本地 JSON 缓存）"""
    cache_key = f"inventory_{store.id}"
    
    # 1. 优先尝试从 Redis 获取
    if use_cache:
        cached_data = cache.get(cache_key)
        if cached_data:
            return cached_data, False
    
    # 2. 尝试从本地 PSM JSON 文件读
    if use_cache and os.path.exists(PSM_CACHE_FILE):
        try:
            with open(PSM_CACHE_FILE, 'r', encoding='utf-8') as f:
                full_cache = json.load(f)
                psm_data = full_cache.get(store.app_id)
                if isinstance(psm_data, dict):
                    data = psm_data.get("data", [])
                    # 确保 UID 是字符串
                    for item in data:
                        if isinstance(item, dict) and 'uid' in item:
                            item['uid'] = str(item['uid'])
                    cache.set(cache_key, data, timeout=INVENTORY_CACHE_TTL)
                    return data, False
        except Exception as e:
            logger.warning(f"PSM JSON 读取失败: {e}")

    # 3. 调用 API
    client = PospalClient(store)
    endpoint = "/pospal-api2/openapi/v1/productOpenApi/queryProductPages"
    try:
        data = client.fetch_pages(endpoint, {"appId": store.app_id})
        # 确保数据写入 PSM JSON 备份
        save_to_psm_json(store.app_id, data)
        cache.set(cache_key, data, timeout=INVENTORY_CACHE_TTL)
        return data, True
    except Exception as e:
        logger.error(f"库存 API 调用失败: {e}")
        return [], False

def update_local_inventory_cache(store, updates):
    """
    智能增量更新本地库存缓存 (Redis + JSON)
    支持：字段覆盖、新商品自动补全、持久化落盘
    updates: [{'uid': 'xxx', 'stock': 10, 'sellPrice': 5.0, ...}, ...]
    """
    if not updates:
        return False
        
    cache_key = f"inventory_{store.id}"
    # 1. 获取当前缓存数据
    inventory_data, _ = get_inventory(store, use_cache=True)
    if inventory_data is None:
        inventory_data = []
        
    # 2. 建立 UID 索引映射表用于快速查找
    inventory_map = {str(item.get('uid')): i for i, item in enumerate(inventory_data)}
    
    modified = False
    new_items_count = 0
    
    for up in updates:
        uid_str = str(up.get('uid'))
        if not uid_str or uid_str == 'None':
            continue
            
        if uid_str in inventory_map:
            # 场景：更新现有商品字段
            idx = inventory_map[uid_str]
            target = inventory_data[idx]
            
            # 智能合并字段 (仅更新传入的字段)
            for field in ['stock', 'sellPrice', 'customerPrice', 'buyPrice', 'name', 'barcode']:
                if field in up and up[field] is not None:
                    if target.get(field) != up[field]:
                        target[field] = up[field]
                        modified = True
        else:
            # 场景：发现新商品，追加到列表末尾
            # 确保 UID 是字符串，且基本字段完整
            new_item = {**up}
            new_item['uid'] = uid_str
            inventory_data.append(new_item)
            modified = True
            new_items_count += 1
            
    if modified:
        # 3. 写回 Redis (使用全局配置的过期时间)
        from .api import INVENTORY_CACHE_TTL
        cache.set(cache_key, inventory_data, timeout=INVENTORY_CACHE_TTL)
        
        # 4. 持久化到 JSON 文件 (通过 app_id 路由)
        from .api import save_to_psm_json
        save_to_psm_json(store.app_id, inventory_data)
        
        msg = f"[{store.name}] 增量同步完成: 更新 {len(updates)-new_items_count} 个, 新增 {new_items_count} 个"
        print(msg) # 用于调试输出
        return True
        
    return False

def save_to_psm_json(app_id, data):
    """保存数据到 PSM JSON 文件"""
    try:
        if not os.path.exists(os.path.dirname(PSM_CACHE_FILE)):
            os.makedirs(os.path.dirname(PSM_CACHE_FILE))
            
        cache_data = {}
        if os.path.exists(PSM_CACHE_FILE):
            with open(PSM_CACHE_FILE, 'r', encoding='utf-8') as f:
                cache_data = json.load(f)
        
        cache_data[app_id] = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "data": data
        }
        
        with open(PSM_CACHE_FILE, 'w', encoding='utf-8') as f:
            json.dump(cache_data, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        logger.warning(f"保存 PSM JSON 失败: {e}")
        return False

def query_sales(store, start_time, end_time):
    """
    原子化缓存查询逻辑：按天拆解请求，历史天永久缓存，今日动态抓取。
    """
    try:
        # 1. 解析请求范围
        start_dt = datetime.strptime(start_time, "%Y-%m-%d %H:%M:%S")
        end_dt = datetime.strptime(end_time, "%Y-%m-%d %H:%M:%S")
        today_dt = timezone.localdate()
        
        all_tickets = []
        # 使用 date 对象进行迭代
        current_date = start_dt.date()
        end_date = end_dt.date()
        
        client = PospalClient(store)
        endpoint = "/pospal-api2/openapi/v1/ticketOpenApi/queryTicketPages"

        while current_date <= end_date:
            date_str = current_date.strftime("%Y-%m-%d")
            
            if current_date < today_dt:
                # --- 历史天：尝试获取原子缓存 ---
                day_cache_key = f"sales_day_{store.app_id}_{date_str}"
                day_tickets = cache.get(day_cache_key)
                
                if day_tickets is None:
                    # 缓存缺失，仅抓取这一天的数据
                    payload = {
                        "appId": store.app_id,
                        "startTime": f"{date_str} 00:00:00",
                        "endTime": f"{date_str} 23:59:59",
                        "noLimitTimeRange": 1
                    }
                    day_tickets = client.fetch_pages(endpoint, payload)
                    # 历史天数据永久缓存 (30天)
                    cache.set(day_cache_key, day_tickets, timeout=2592000)
                
                all_tickets.extend(day_tickets)
                
            else:
                # --- 今日：动态缓存 ---
                today_cache_key = f"sales_today_{store.app_id}"
                today_tickets = cache.get(today_cache_key)
                
                if today_tickets is None:
                    # 抓取今日截至目前的订单
                    payload = {
                        "appId": store.app_id,
                        "startTime": f"{date_str} 00:00:00",
                        "endTime": f"{date_str} 23:59:59", 
                        "noLimitTimeRange": 1
                    }
                    today_tickets = client.fetch_pages(endpoint, payload)
                    # 今日数据短时间缓存 (15分钟)
                    cache.set(today_cache_key, today_tickets, timeout=900)
                
                all_tickets.extend(today_tickets)
            
            current_date += timedelta(days=1)
            
        # 4. 内存中的精确时间过滤 (处理开始/结束时间不在 00:00/23:59 的情况)
        filtered_tickets = []
        for t in all_tickets:
            # 银豹销售订单的时间字段名为 datetime
            t_time = t.get('datetime')
            if t_time and start_time <= t_time <= end_time:
                filtered_tickets.append(t)
        
        return filtered_tickets

    except Exception as e:
        logger.error(f"[{store.name}] 原子化查询失败: {e}")
        return []

def get_today_sales_summary(stores, force_refresh=False):
    """获取今日全店汇总营业额和订单数（缓存1小时）"""
    cache_key = "today_sales_summary"
    today_str = timezone.localdate().strftime("%Y-%m-%d")

    if not force_refresh:
        cached = cache.get(cache_key)
        if cached and cached.get('date') == today_str:
            return cached

    now = timezone.localtime(timezone.now())
    start_str = f"{today_str} 00:00:00"
    end_str = now.strftime("%Y-%m-%d %H:%M:%S")

    total_amount = 0.0
    total_count = 0
    for store in stores:
        try:
            tickets = query_sales(store, start_str, end_str)
            for t in tickets:
                if t.get('invalid') == 1:
                    continue  # 跳过作废单
                total_amount += float(t.get('totalAmount', 0))
                total_count += 1
        except Exception as e:
            logger.error(f"查询门店 {store.name} 今日销售失败: {e}")

    result = {
        'date': today_str,
        'total_amount': round(total_amount, 2),
        'total_count': total_count,
        'updated_at': now.strftime("%H:%M"),
    }
    cache.set(cache_key, result, timeout=3600)  # 缓存1小时
    return result


def update_product_info(store, uid, stock=None, buy_price=None, sell_price=None):
    client = PospalClient(store)
    endpoint = "/pospal-api2/openapi/v1/productOpenApi/updateProductInfo"
    product_info = {"uid": uid}
    if stock is not None: product_info["stock"] = int(stock)
    if buy_price is not None: product_info["buyPrice"] = buy_price
    if sell_price is not None: product_info["sellPrice"] = sell_price
    
    payload = {"appId": store.app_id, "productInfo": product_info}
    resp = client.request(endpoint, payload)
    return {"status": resp.status, "messages": resp.messages, "data": resp.data}

def query_single_product(store, barcode):
    """店员实时核对专用 (受 50 次限额保护)"""
    client = PospalClient(store)
    # 使用专门的单品条码查询接口，避免 queryProductPages 忽略过滤条件的问题
    endpoint = "/pospal-api2/openapi/v1/productOpenApi/queryProductByBarcode"
    payload = {"appId": store.app_id, "barcode": barcode}
    
    resp = client.request(endpoint, payload, quota_action="clerk_live", quota_limit=CLERK_DAILY_LIMIT)
    if resp.is_success():
        # 该接口直接返回商品对象，无需从 result 列表中提取
        return resp.data
    return None

# 辅助函数保持不变或根据需要精简
def get_time_range_from_mode(mode):
    now = timezone.localtime(timezone.now())
    today = now.date()
    end = datetime(today.year, today.month, today.day, 23, 59, 59)

    if mode == "today":
        start = datetime(today.year, today.month, today.day, 0, 0, 0)
        label = today.strftime("%Y-%m-%d")
    elif mode == "yesterday":
        yd = today - timedelta(days=1)
        start = datetime(yd.year, yd.month, yd.day, 0, 0, 0)
        end = datetime(yd.year, yd.month, yd.day, 23, 59, 59)
        label = yd.strftime("%Y-%m-%d")
    elif mode == "3days":
        start_date = today - timedelta(days=2)
        start = datetime(start_date.year, start_date.month, start_date.day, 0, 0, 0)
        label = f"{start_date.strftime('%m-%d')} ~ {today.strftime('%m-%d')}(近3天)"
    elif mode == "7days":
        start_date = today - timedelta(days=6)
        start = datetime(start_date.year, start_date.month, start_date.day, 0, 0, 0)
        label = f"{start_date.strftime('%m-%d')} ~ {today.strftime('%m-%d')}(近7天)"
    elif mode == "15days":
        start_date = today - timedelta(days=14)
        start = datetime(start_date.year, start_date.month, start_date.day, 0, 0, 0)
        label = f"{start_date.strftime('%m-%d')} ~ {today.strftime('%m-%d')}(近15天)"
    elif mode == "week":
        start_date = today - timedelta(days=today.weekday())
        start = datetime(start_date.year, start_date.month, start_date.day, 0, 0, 0)
        label = f"{start_date.strftime('%m-%d')} ~ {today.strftime('%m-%d')}(本周)"
    elif mode == "month":
        start_date = today.replace(day=1)
        start = datetime(start_date.year, start_date.month, start_date.day, 0, 0, 0)
        label = f"{start_date.strftime('%m-%d')} ~ {today.strftime('%m-%d')}(本月)"
    else:
        start = datetime(today.year, today.month, today.day, 0, 0, 0)
        label = today.strftime("%Y-%m-%d")

    return start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S"), label

def query_categories(store, use_cache=True):
    """获取商品分类（支持缓存）"""
    cache_key = f"categories_{store.app_id}"
    if use_cache:
        cached = cache.get(cache_key)
        if cached:
            return cached

    client = PospalClient(store)
    endpoint = "/pospal-api2/openapi/v1/productOpenApi/queryProductCategoryPages"
    try:
        categories = client.fetch_pages(endpoint, {"appId": store.app_id})
        if categories:
            # 缓存 24 小时
            cache.set(cache_key, categories, timeout=2592000)
        return categories
    except Exception as e:
        logger.error(f"[{store.name}] 获取分类失败: {e}")
        return []

def query_stock_flows(store, start_time, end_time):
    """分页查询所有货单（调货/进货/退货）"""
    client = PospalClient(store)
    endpoint = "/pospal-api2/openapi/v1/stockFlowOpenApi/queryStockFlowPages"
    payload = {
        "appId": store.app_id,
        "startTime": start_time,
        "excludeEndTime": end_time,
    }
    return client.fetch_pages(endpoint, payload)


def get_unconfirmed_transfers(stores):
    """查询所有门店近3天的未收货调货单，按接收方门店分组"""
    now = timezone.localtime(timezone.now())
    start_str = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    end_str = now.strftime("%Y-%m-%d %H:%M:%S")

    # 建立 appId -> 门店名 的映射
    store_name_map = {s.app_id: s.name for s in stores}

    # 用货单 id 去重，避免多个门店查到同一条货单
    all_unconfirmed = {}
    for store in stores:
        try:
            flows = query_stock_flows(store, start_str, end_str)
            for f in flows:
                if (f.get('stockflowTypeNumber') == 12
                        and f.get('confirmationRequired') == 1
                        and f.get('confirmed') == 0
                        and f.get('operatorUserAppId') != f.get('toUserAppId')
                        and f.get('id') not in all_unconfirmed):
                    all_unconfirmed[f.get('id')] = f
        except Exception as e:
            logger.error(f"查询门店 {store.name} 货单失败: {e}")

    # 排除4秒内内容相同的货单对（被拒绝自动退回的）
    filtered = _remove_rejected_pairs(list(all_unconfirmed.values()))

    # 按接收方（toUserAppId）分组
    grouped = {}
    for f in filtered:
        to_app_id = f.get('toUserAppId', '')
        store_name = store_name_map.get(to_app_id, to_app_id)
        if store_name not in grouped:
            grouped[store_name] = {'store_name': store_name, 'count': 0, 'items': []}
        grouped[store_name]['count'] += 1
        grouped[store_name]['items'].append(f)

    return list(grouped.values())


def _flow_content_signature(flow):
    """生成货单内容签名，用于判断两条货单内容是否相同"""
    items = flow.get('items', [])
    parts = sorted(
        f"{item.get('barcode', '')}:{item.get('updateStock', 0)}"
        for item in items
    )
    return '|'.join(parts)


def _remove_rejected_pairs(flows):
    """移除4秒内内容相同的货单对（被拒绝自动退回的），两条都排除"""
    if len(flows) < 2:
        return flows

    sorted_flows = sorted(flows, key=lambda f: f.get('createdDateTime', ''))
    remove_ids = set()

    for i in range(len(sorted_flows)):
        if sorted_flows[i].get('id') in remove_ids:
            continue
        for j in range(i + 1, len(sorted_flows)):
            if sorted_flows[j].get('id') in remove_ids:
                continue
            try:
                t1 = datetime.strptime(sorted_flows[i]['createdDateTime'], "%Y-%m-%d %H:%M:%S")
                t2 = datetime.strptime(sorted_flows[j]['createdDateTime'], "%Y-%m-%d %H:%M:%S")
                if abs((t2 - t1).total_seconds()) > 4:
                    break  # 已排序，后面时间差只会更大
            except (KeyError, ValueError):
                continue
            if _flow_content_signature(sorted_flows[i]) == _flow_content_signature(sorted_flows[j]):
                remove_ids.add(sorted_flows[i].get('id'))
                remove_ids.add(sorted_flows[j].get('id'))
                break

    return [f for f in flows if f.get('id') not in remove_ids]


def create_purchase_order(store, to_user_app_id, items, remarks=""):
    client = PospalClient(store)
    endpoint = "/pospal-api2/openapi/v1/stockFlowOpenApi/createStockFlow"
    payload = {
        "appId": store.app_id,
        "stockFlow": {
            "toUserAppId": to_user_app_id,
            "createdDateTime": timezone.localtime(timezone.now()).strftime("%Y-%m-%d %H:%M:%S"),
            "stockflowTypeNumber": 12,
            "remarks": remarks,
            "items": items
        }
    }
    resp = client.request(endpoint, payload)
    return {"status": resp.status, "messages": resp.messages, "data": resp.data}

def refresh_inventory_cache(store):
    """强制刷新库存缓存并保存到本地 JSON"""
    data, is_api = get_inventory(store, use_cache=False)
    if is_api:
        save_to_psm_json(store.app_id, data)
    return data

def get_inventory_cache_status(store):
    """获取单店缓存状态"""
    cache_key = f"inventory_{store.id}"
    cached_data = cache.get(cache_key)
    
    # 尝试从 JSON 获取时间戳
    json_timestamp = "未知"
    if os.path.exists(PSM_CACHE_FILE):
        try:
            with open(PSM_CACHE_FILE, 'r', encoding='utf-8') as f:
                store_cache = json.load(f).get(store.app_id)
                if store_cache:
                    json_timestamp = store_cache.get("timestamp", "未知")
        except: pass

    return {
        "has_cache": cached_data is not None,
        "record_count": len(cached_data) if cached_data else 0,
        "refresh_time": json_timestamp,
        "store_id": store.id,
        "store_name": store.name
    }

def get_all_inventory_cache_status():
    """获取所有门店缓存状态"""
    return [get_inventory_cache_status(s) for s in Store.objects.filter(is_active=True)]

def query_api_quota(store):
    """
    查询 API 访问量限制及使用情况
    返回: [{'appId': '...', 'limitTimes': 3000, 'haveAcessTimes': 100, 'remaining': 2900}, ...]
    """
    client = PospalClient(store)
    endpoint = "/pospal-api2/openapi/v1/openApiLimitAccess/queryDailyAccessTimesLog"
    
    today = timezone.localdate().strftime("%Y-%m-%d")
    payload = {
        "appId": store.app_id,
        "beginDate": today,
        "endDate": today
    }
    
    resp = client.request(endpoint, payload, use_quota=False)
    if resp.is_success() and resp.data:
        quotas = []
        for item in resp.data:
            limit = item.get('limitTimes', 0)
            used = item.get('haveAcessTimes', 0)
            quotas.append({
                'appId': item.get('appId'),
                'limitTimes': limit,
                'haveAcessTimes': used,
                'remaining': max(0, limit - used)
            })
        return quotas
    return []

def clear_store_cache(store, cache_type="all"):
    """清理门店相关的各类缓存"""
    if cache_type in ["categories", "all"]:
        cache.delete(f"categories_{store.app_id}")
        logger.info(f"[{store.name}] 分类缓存已清理")
        
    if cache_type in ["sales", "all"]:
        # 尝试通过 Redis 模式清理销售流水缓存
        try:
            import redis
            # 这里的 DB 索引 1 需与 settings.py 中的 CACHES 一致
            r = redis.from_url("redis://127.0.0.1:6379/1")
            # Django Redis 默认 Key 前缀通常包含 :1:
            pattern = f":1:sales_{store.app_id}_*"
            keys = r.keys(pattern)
            if keys:
                r.delete(*keys)
                logger.info(f"[{store.name}] 已清理 {len(keys)} 条销售缓存")
        except Exception as e:
            logger.error(f"[{store.name}] 清理销售缓存失败: {e}")
