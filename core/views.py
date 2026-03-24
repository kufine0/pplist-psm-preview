import logging
import json
import os
from decimal import Decimal
from datetime import datetime, timedelta
from django.shortcuts import render, redirect
from django.urls import reverse
from django.contrib.auth import login, logout, authenticate
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.contrib import messages
from django.http import JsonResponse
from django.utils import timezone
from django.conf import settings
from django.core.cache import cache

from .models import Store, Clerk, PurchaseOrder, InventoryCorrection, SystemSettings, InventoryAnalysisRecord
from . import api as pospal_api
from .services.correction import CorrectionService
from .services.purchase import PurchaseService
from .services.inventory import InventoryService
from .notifications import render_template

logger = logging.getLogger(__name__)

def get_client_ip(request):
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        ip = x_forwarded_for.split(',')[0]
    else:
        ip = request.META.get('REMOTE_ADDR')
    return ip

def login_view(request):
    if request.user.is_authenticated:
        return redirect('dashboard')
    if request.method == 'POST':
        form = AuthenticationForm(request, data=request.POST)
        if form.is_valid():
            user = authenticate(username=form.cleaned_data.get('username'), 
                              password=form.cleaned_data.get('password'))
            if user:
                login(request, user)
                return redirect('dashboard')
        messages.error(request, '用户名或密码错误')
    else:
        form = AuthenticationForm()
    return render(request, 'login.html', {'form': form})

def logout_view(request):
    logout(request)
    return redirect('login')

@login_required
def dashboard(request):
    stores = Store.objects.filter(is_active=True)
    
    # 从缓存加载上一次查询结果，实现页面间持久化
    cached_transfers = cache.get('last_transfer_results')
    transfer_results = cached_transfers['data'] if cached_transfers else None
    transfer_updated_at = cached_transfers['time'] if cached_transfers else None

    if request.method == 'POST':
        if 'refresh_cache' in request.POST:
            store = Store.objects.get(id=request.POST.get('store_id'))
            pospal_api.refresh_inventory_cache(store)
            messages.success(request, f"「{store.name}」库存缓存已刷新")
        elif 'test_notification' in request.POST:
            from .notifications import send_notification
            send_notification("🔔 这是一条来自系统的测试通知，看到说明配置正常！")
            messages.success(request, "测试通知已发送，请检查接收端")
        elif 'refresh_sales' in request.POST:
            sales = pospal_api.get_today_sales_summary(stores, force_refresh=True)
            messages.success(request, f"营业数据已刷新（截至 {sales['updated_at']}）")
        elif 'check_transfers' in request.POST or 'notify_transfers' in request.POST:
            transfer_results = pospal_api.get_unconfirmed_transfers(stores)
            total = sum(r['count'] for r in transfer_results)
            
            # 更新缓存
            transfer_updated_at = timezone.localtime(timezone.now()).strftime('%H:%M')
            cache.set('last_transfer_results', {
                'data': transfer_results,
                'time': transfer_updated_at
            }, timeout=1800) # 缓存30分钟
            
            if 'notify_transfers' in request.POST:
                from .notifications import send_notification
                if transfer_results:
                    lines = []
                    for r in transfer_results:
                        store_name = r['store_name']
                        count = r['count']
                        detail_lines = []
                        for item in r['items'][:5]:
                            created = item.get('createdDateTime', '')[:10]
                            product_names = ', '.join(
                                f"{p.get('productName', '')}×{p.get('updateStock', 0)}"
                                for p in item.get('items', [])[:3]
                            )
                            if len(item.get('items', [])) > 3:
                                product_names += f" 等{len(item['items'])}项"
                            detail_lines.append(f"  • {created} {product_names}")
                        
                        detail_str = "\n".join(detail_lines)
                        line = render_template(
                            "transfer_reminder_item",
                            "🏪 {store_name} ({count}单)\n{detail_str}",
                            store_name=store_name, count=count, detail_str=detail_str
                        )
                        lines.append(line)
                    items_str = "\n".join(lines)
                    msg = render_template(
                        "transfer_reminder_main",
                        "📦 未收货调货单提醒\n\n以下门店有调货单未确认收货：\n\n{items_str}\n\n共 {total} 单未确认",
                        items_str=items_str, total=total
                    )
                    send_notification(msg)
                    messages.success(request, f"已推送通知：{total} 单未确认收货")
                else:
                    send_notification("📦 未收货调货单提醒\n\n所有门店近3天的调货单均已确认收货 ✓")
                    messages.success(request, "已推送通知：全部已确认")
            else:
                if total > 0:
                    messages.warning(request, f"查询完成：共 {total} 单未确认收货")
                else:
                    messages.success(request, "查询完成：所有门店近3天调货单均已确认收货")

    # 极简统计数据
    pending_count = InventoryCorrection.objects.filter(status='pending').count()
    processed_count = InventoryCorrection.objects.exclude(status='pending').count()
    
    # 读取营业额缓存（不调用 API，仅读缓存）
    sales_cache = cache.get('today_sales_summary')
    today_str = timezone.localdate().strftime("%Y-%m-%d")
    sales_summary = sales_cache if sales_cache and sales_cache.get('date') == today_str else None

    context = {
        'stores': stores,
        'clerk_count': Clerk.objects.filter(is_active=True).count(),
        'order_today': PurchaseOrder.objects.filter(created_at__date=timezone.localdate()).count(),
        'pending_purchase_count': PurchaseOrder.objects.filter(status='pending').count(),
        'correction_today': InventoryCorrection.objects.filter(created_at__date=timezone.localdate()).count(),
        'pending_count': pending_count,
        'processed_count': processed_count,
        'cache_status': pospal_api.get_all_inventory_cache_status(),
        'transfer_results': transfer_results,
        'transfer_updated_at': transfer_updated_at,
        'sales_summary': sales_summary,
    }
    return render(request, 'dashboard.html', context)

@login_required
def admin_correction_list(request):
    """后台审批中心：包含库存校正和进货单审批"""
    if request.method == 'POST':
        action = request.POST.get('action')
        
        # 处理进货单审批
        if action == 'purchase_approve':
            pid = request.POST.get('purchase_id')
            success, msg = PurchaseService.process_approval(pid)
            if success: messages.success(request, msg)
            else: messages.error(request, msg)
        elif action == 'purchase_reject':
            pid = request.POST.get('purchase_id')
            success, msg = PurchaseService.process_rejection(pid)
            if success: messages.success(request, msg)
            else: messages.error(request, msg)
            
        # 处理库存校正审批
        elif action == 'approve':
            cid = request.POST.get('correction_id')
            success, msg = CorrectionService.process_approval(cid)
            if success: messages.success(request, msg)
            else: messages.error(request, msg)
        elif action == 'reject':
            cid = request.POST.get('correction_id')
            CorrectionService.reject(cid, request.POST.get('reject_reason', ''))
            messages.success(request, "已驳回申请")
            
        return redirect('admin_correction_list')

    return render(request, 'admin/correction_list.html', {
        'corrections': InventoryCorrection.objects.select_related('store', 'clerk').order_by('-created_at'),
        'pending_correction_count': InventoryCorrection.objects.filter(status='pending').count(),
        'purchase_orders': PurchaseOrder.objects.select_related('store', 'clerk').order_by('-created_at'),
        'pending_purchase_count': PurchaseOrder.objects.filter(status='pending').count()
    })

@login_required
def admin_get_live_stock(request):
    """AJAX: 管理员核对实时库存"""
    barcode = request.GET.get('barcode')
    store_id = request.GET.get('store_id')
    try:
        store = Store.objects.get(id=store_id)
        # 修正：改用专门的单品条码查询接口，避免分页接口过滤失效的问题
        client = pospal_api.PospalClient(store)
        resp = client.request("/pospal-api2/openapi/v1/productOpenApi/queryProductByBarcode", 
                            {"appId": store.app_id, "barcode": barcode})
        if resp.is_success() and resp.data:
            stock = resp.data.get('stock', 0)
            return JsonResponse({'status': 'success', 'stock': stock})
    except Exception as e:
        logger.error(f"管理员核对库存失败: {e}")
        return JsonResponse({'status': 'error', 'message': str(e)})
    return JsonResponse({'status': 'error', 'message': '未找到商品'})

@login_required
def admin_mark_correction_checked(request):
    """AJAX: 标记校正单已执行过实时核对"""
    if request.method == 'POST':
        cid = request.POST.get('correction_id')
        try:
            correction = InventoryCorrection.objects.get(id=cid)
            correction.is_live_checked = True
            correction.save()
            return JsonResponse({'status': 'success'})
        except InventoryCorrection.DoesNotExist:
            return JsonResponse({'status': 'error', 'message': '记录不存在'})
    return JsonResponse({'status': 'error', 'message': '非法请求'}, status=400)


# ==================== 店员系统 ====================

def clerk_login(request):
    if request.session.get('clerk_id'):
        return redirect('clerk_dashboard')
    if request.method == 'POST':
        job_number = request.POST.get('job_number', '').strip()
        pwd = request.POST.get('password', '').strip()
        try:
            clerk = Clerk.objects.select_related('store').get(job_number=job_number, is_active=True)
            if clerk.password == pwd and clerk.store.can_login:
                # 注意：由于我们要触发 user_logged_in 信号，且 Clerk 没有关联 User 模型，
                # 我们需要手动处理通知，或者在信号中通过 Session 获取店员信息。
                # 我已在 signals.py 中写好了通过 Session 获取 clerk_id 的逻辑。
                
                request.session.update({
                    'clerk_id': clerk.id, 'clerk_name': clerk.name,
                    'store_id': clerk.store.id, 'store_name': clerk.store.name,
                    'can_view_price': clerk.can_view_price
                })
                
                # 发送店员登录通知
                try:
                    from .notifications import send_notification
                    ip = get_client_ip(request)
                    now_str = timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')
                    msg = render_template(
                        "clerk_login",
                        "👤 店员登录提醒\n店员: {clerk_name}\n门店: {store_name}\n时间: {now_str}\nIP: {ip}",
                        clerk_name=clerk.name, store_name=clerk.store.name, now_str=now_str, ip=ip
                    )
                    send_notification(msg, event_type='clerk_login')
                except Exception as e:
                    logger.error(f"发送店员登录通知失败: {e}")
                    
                return redirect('clerk_dashboard')
            messages.error(request, '工号或密码错误')
        except Clerk.DoesNotExist:
            messages.error(request, '工号不存在')
    return render(request, 'clerk/login.html')

def clerk_logout(request):
    request.session.flush()
    return redirect('clerk_login')

def clerk_dashboard(request):
    cid = request.session.get('clerk_id')
    if not cid: return redirect('clerk_login')
    clerk = Clerk.objects.get(id=cid)
    
    # 获取统计数据 (可选，增加仪表盘价值)
    today = timezone.localdate()
    stats = {
        'purchase_today': PurchaseOrder.objects.filter(clerk=clerk, created_at__date=today).count(),
        'correction_today': InventoryCorrection.objects.filter(clerk=clerk, created_at__date=today).count()
    }
    
    return render(request, 'clerk/dashboard.html', {
        'clerk': clerk, 
        'store': clerk.store,
        'stats': stats
    })

def clerk_inventory_distribution(request):
    """店员端查询商品在各店的库存分布 (屏蔽进价)"""
    clerk_id = request.session.get('clerk_id')
    if not clerk_id: return redirect('clerk_login')
    
    keyword = request.GET.get('keyword', '').strip()
    clerk = Clerk.objects.get(id=clerk_id)
    store = clerk.store
    stores = Store.objects.filter(is_active=True)
    
    product_map = {}
    if keyword:
        for s in stores:
            inventory, _ = pospal_api.get_inventory(s, use_cache=True)
            cache_status = pospal_api.get_inventory_cache_status(s)
            refresh_time = cache_status.get('refresh_time')
            
            for p in inventory:
                name = str(p.get('name') or '')
                barcode = str(p.get('barcode') or '')
                if keyword.lower() in name.lower() or keyword.lower() in barcode.lower():
                    if barcode not in product_map:
                        product_map[barcode] = {
                            'name': name,
                            'barcode': barcode,
                            'store_data': []
                        }
                    
                    product_map[barcode]['store_data'].append({
                        'store_name': s.name,
                        'stock': p.get('stock', 0),
                        'sell_price': p.get('sellPrice'),
                        'customer_price': p.get('customerPrice'),
                        'refresh_time': refresh_time
                    })
    
    results = sorted(product_map.values(), key=lambda x: x['name'])[:50]
    return render(request, 'clerk/inventory_distribution.html', {
        'keyword': keyword,
        'results': results,
        'stores_count': stores.count(),
        'store': store,
        'clerk': clerk
    })

def clerk_ajax_live_distribution(request):
    """AJAX: 店员端获取某个条码在所有店的实时库存 (15秒冷却, 屏蔽进价)"""
    clerk_id = request.session.get('clerk_id')
    if not clerk_id: return JsonResponse({'error': '未登录'}, status=401)
    
    barcode = request.GET.get('barcode', '').strip()
    if not barcode: return JsonResponse({'error': '条码不能为空'}, status=400)
    
    # 频率限制: 15秒 (每个条码/每个店员)
    limit_key = f"clerk_sync_limit_{clerk_id}_{barcode}"
    if cache.get(limit_key):
        return JsonResponse({'error': '同步过于频繁，请15秒后再试'}, status=429)
        
    stores = Store.objects.filter(is_active=True)
    live_results = []
    
    for s in stores:
        try:
            client = pospal_api.PospalClient(s)
            resp = client.request("/pospal-api2/openapi/v1/productOpenApi/queryProductByBarcode", 
                                {"appId": s.app_id, "barcode": barcode}, 
                                quota_action="clerk_live", quota_limit=50)
            
            if resp.is_success() and resp.data:
                product_data = resp.data
                # 后台悄悄更新全量缓存 (含进价)
                pospal_api.update_local_inventory_cache(s, [product_data])
                
                # 仅将非敏感数据返回给店员前端
                live_results.append({
                    'store_id': s.id,
                    'stock': float(product_data.get('stock', 0)),
                    'sell_price': product_data.get('sellPrice'),
                    'customer_price': product_data.get('customerPrice'),
                    'refresh_time': timezone.localtime(timezone.now()).strftime('%H:%M')
                })
        except Exception as e:
            logger.error(f"[{s.name}] 店员实时同步失败: {e}")
            
    # 设置 15 秒冷却
    cache.set(limit_key, True, timeout=15)
    
    return JsonResponse({'status': 'success', 'data': live_results})

def clerk_create_correction(request):
    """库存校正录入页面 (包含历史记录)"""
    cid = request.session.get('clerk_id')
    if not cid: return redirect('clerk_login')
    clerk = Clerk.objects.get(id=cid)
    
    # 获取历史记录
    history = InventoryCorrection.objects.filter(clerk=clerk).order_by('-created_at')[:10]
    
    return render(request, 'clerk/create_correction.html', {
        'clerk': clerk,
        'store': clerk.store,
        'correction_history': history
    })

def clerk_search_products(request):
    """AJAX: 纯缓存搜索"""
    clerk_id = request.session.get('clerk_id')
    if not clerk_id: return JsonResponse({'error': '未登录'}, status=401)
    
    keyword = request.GET.get('keyword', '').strip().lower()
    store = Clerk.objects.get(id=clerk_id).store
    inventory, _ = pospal_api.get_inventory(store)
    
    logger.info(f"[{store.name}] Search keyword: '{keyword}', Total inventory size: {len(inventory)}")
    if inventory:
        logger.info(f"Sample item from inventory: {inventory[0]}")
    
    results = []
    for p in inventory:
        name = str(p.get('name') or '').lower()
        barcode = str(p.get('barcode') or '').lower()
        if keyword in name or keyword in barcode:
            item = {
                'barcode': p.get('barcode'), 
                'name': p.get('name'),
                'stock': p.get('stock', 0), 
                'uid': p.get('uid')
            }
            results.append(item)
            if len(results) >= 20: break
            
    logger.info(f"[{store.name}] Search found {len(results)} items")
    return JsonResponse({'products': results})

def clerk_search_by_barcode(request):
    """AJAX: 通过完整条码调用 Pospal API 精确查询商品（用于新建商品不在缓存的情况）"""
    clerk_id = request.session.get('clerk_id')
    if not clerk_id:
        return JsonResponse({'error': '未登录'}, status=401)

    barcode = request.GET.get('barcode', '').strip()
    if not barcode:
        return JsonResponse({'error': '条码不能为空'}, status=400)

    store = Clerk.objects.get(id=clerk_id).store
    logger.info(f"[{store.name}] Barcode API search: '{barcode}'")

    # 1) 先查缓存，有就直接返回（节省 API 配额）
    inventory, _ = pospal_api.get_inventory(store)
    for p in inventory:
        if str(p.get('barcode', '')) == barcode:
            logger.info(f"[{store.name}] Barcode '{barcode}' found in cache")
            return JsonResponse({'product': {
                'barcode': p.get('barcode'),
                'name': p.get('name'),
                'stock': p.get('stock', 0),
                'uid': p.get('uid'),
                'source': 'cache',
            }})

    # 2) 缓存没有，检查配额后调用 Pospal API
    allowed, usage = pospal_api.QuotaManager.check_and_inc(
        store.id, "clerk_barcode_search", limit=100
    )
    if not allowed:
        return JsonResponse({'error': f'今日条码搜索次数已达上限 ({usage}/100)'}, status=429)

    product = pospal_api.query_single_product(store, barcode)
    if product:
        logger.info(f"[{store.name}] Barcode '{barcode}' found via API: {product.get('name')}")

        # 将 API 查到的新商品追加到 Redis 缓存，避免后续重复消耗配额
        cache_key = f"inventory_{store.id}"
        cached_data = cache.get(cache_key)
        if cached_data is not None:
            cached_data.append({
                'barcode': product.get('barcode', barcode),
                'name': product.get('name'),
                'stock': product.get('stock', 0),
                'uid': product.get('uid'),
                'buyPrice': product.get('buyPrice'),
                'sellPrice': product.get('sellPrice'),
            })
            cache.set(cache_key, cached_data, timeout=pospal_api.INVENTORY_CACHE_TTL)
            logger.info(f"[{store.name}] Barcode '{barcode}' appended to inventory cache")

        return JsonResponse({'product': {
            'barcode': product.get('barcode', barcode),
            'name': product.get('name'),
            'stock': product.get('stock', 0),
            'uid': product.get('uid'),
            'source': 'api',
        }})

    logger.info(f"[{store.name}] Barcode '{barcode}' not found")
    return JsonResponse({'error': '未找到该条码对应的商品'}, status=404)


def clerk_get_live_stock(request):
    """AJAX: 选中商品核对实时库存 (受 50 次限额保护)"""
    barcode = request.GET.get('barcode')
    clerk = Clerk.objects.get(id=request.session.get('clerk_id'))
    
    # 检查配额
    allowed, usage = pospal_api.QuotaManager.check_and_inc(clerk.store.id, "clerk_live", limit=50)
    
    if allowed:
        product = pospal_api.query_single_product(clerk.store, barcode)
        if product:
            return JsonResponse({'status': 'success', 'stock': product.get('stock', 0), 'usage': usage})
    
    # 配额超限或查询失败，退回到缓存
    inventory, _ = pospal_api.get_inventory(clerk.store)
    for p in inventory:
        if p.get('barcode') == barcode:
            return JsonResponse({'status': 'success', 'stock': p.get('stock', 0), 'quota_exceeded': not allowed})
            
    return JsonResponse({'status': 'error', 'message': '商品不存在'})

def clerk_submit_correction(request):
    """AJAX: 提交校正单"""
    clerk = Clerk.objects.get(id=request.session.get('clerk_id'))
    items = json.loads(request.POST.get('items_json', '[]'))
    if not items: return JsonResponse({'error': '列表为空'}, status=400)
    
    correction = CorrectionService.create_correction(clerk.store, clerk, items, request.POST.get('remarks', ''))
    return JsonResponse({'status': 'success', 'id': correction.id})

def clerk_create_purchase(request):
    """创建进货单"""
    clerk = Clerk.objects.get(id=request.session.get('clerk_id'))
    if request.method == 'POST':
        items = [] # 解析逻辑略... 保持原有解析或简化
        # (解析逻辑通常较长，建议在下一阶段放入 PurchaseService)
        # 这里为了快速修复，我们假设前端已经格式化好 JSON
        raw_items = request.POST.get('items_json')
        if raw_items:
            success, result = PurchaseService.create_purchase_request(clerk.store, clerk, json.loads(raw_items), 
                                                                    remarks=request.POST.get('remarks', ''))
            if success: messages.success(request, "进货申请已提交，请等待后台审核")
            else: messages.error(request, f"提交失败: {result}")
        return redirect('clerk_create_purchase')

    history = PurchaseOrder.objects.filter(clerk=clerk).order_by('-created_at')[:10]
    
    # 获取库存缓存用于显示名称 (兼容旧记录)
    try:
        inventory_data, _ = pospal_api.get_inventory(clerk.store)
        product_name_map = {str(p.get('barcode')): p.get('name', '') for p in inventory_data}
    except:
        product_name_map = {}

    return render(request, 'clerk/create_purchase.html', {
        'clerk': clerk, 
        'store': clerk.store, 
        'purchase_history': history,
        'product_name_map': product_name_map
    })

def clerk_correction_history(request):
    clerk = Clerk.objects.get(id=request.session.get('clerk_id'))
    return render(request, 'clerk/correction_history.html', {
        'corrections': InventoryCorrection.objects.filter(clerk=clerk).order_by('-created_at'),
        'store': clerk.store
    })

# ==================== 系统工具 ====================

@login_required

@login_required
def ajax_refresh_single_cache(request):
    """AJAX: 刷新单店库存缓存"""
    store_id = request.GET.get('store_id')
    try:
        store = Store.objects.get(id=store_id)
        data = pospal_api.refresh_inventory_cache(store)
        refresh_time = timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')
        return JsonResponse({
            'status': 'success',
            'store_name': store.name,
            'record_count': len(data) if data else 0,
            'refresh_time': refresh_time
        })
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': str(e)})

@login_required
def cache_management(request):
    """库存缓存管理视图"""
    stores = Store.objects.filter(is_active=True)
    
    if request.method == 'POST':
        action = request.POST.get('action')
        store_id = request.POST.get('store_id')
        
        if action == 'refresh_all':
            # 禁用同步全量刷新，前端已改为 AJAX 逐店同步
            messages.info(request, "全量刷新已由前端 AJAX 接管")
        elif 'refresh_api_quota' in request.POST:
            # 查询所有门店的 API 配额（接口可能返回全部门店，用 appId 去重）
            quota_by_appid = {}
            store_map = {s.app_id: s.name for s in stores}
            for store in stores:
                try:
                    quota_list = pospal_api.query_api_quota(store)
                    for q in quota_list:
                        app_id = q.get('appId')
                        if app_id and app_id in store_map and app_id not in quota_by_appid:
                            q['name'] = store_map[app_id]
                            limit = q.get('limitTimes', 300)
                            rem = q.get('remaining', 0)
                            if limit > 0:
                                ratio = rem / limit
                                if ratio < 0.2: q['status_class'] = 'danger'
                                elif ratio < 0.5: q['status_class'] = 'warning'
                                else: q['status_class'] = ''
                            else:
                                q['status_class'] = 'danger'
                            quota_by_appid[app_id] = q
                except Exception as e:
                    logger.error(f"查询门店 {store.name} API配额失败: {e}")
                # 如果已经收集齐所有门店，提前退出（节省 API 调用）
                if len(quota_by_appid) >= len(store_map):
                    break
            all_quotas = list(quota_by_appid.values())
            if all_quotas:
                cache.set('api_quota_list', all_quotas, timeout=86400)
                messages.success(request, f"API 配额已更新 (共匹配 {len(all_quotas)} 家门店)")
            else:
                messages.error(request, "更新失败，请检查 API 配置")
        elif action == 'refresh_categories' and store_id:
            try:
                store = Store.objects.get(id=store_id)
                pospal_api.clear_store_cache(store, cache_type='categories')
                pospal_api.query_categories(store)
                messages.success(request, f"门店「{store.name}」分类缓存已刷新")
            except Exception as e:
                messages.error(request, f"分类刷新失败: {str(e)}")
        elif action == 'clear_sales' and store_id:
            try:
                store = Store.objects.get(id=store_id)
                pospal_api.clear_store_cache(store, cache_type='sales')
                messages.success(request, f"门店「{store.name}」销售缓存已重置")
            except Exception as e:
                messages.error(request, f"销售缓存清理失败: {str(e)}")
        elif store_id:
            try:
                store = Store.objects.get(id=store_id)
                pospal_api.refresh_inventory_cache(store)
                messages.success(request, f"门店「{store.name}」库存缓存已刷新")
            except Exception as e:
                messages.error(request, f"刷新失败: {str(e)}")
        
        return redirect('cache_management')

    return render(request, 'admin/cache.html', {
        'stores': stores,
        'cache_status': pospal_api.get_all_inventory_cache_status(),
        'api_quota_list': cache.get('api_quota_list', []),
    })

def inventory_cache(request):
    """兼容旧路径，直接分发请求"""
    return cache_management(request)

@login_required
def log_viewer(request):
    lines = request.GET.get('lines', '100')
    log_path = os.path.join(settings.BASE_DIR, 'logs/app.log')
    content = "日志文件不存在"
    if os.path.exists(log_path):
        with open(log_path, 'r') as f:
            all_lines = f.readlines()
            content = "".join(reversed(all_lines[-int(lines):]))
    return render(request, 'admin/logs.html', {
        'log_content': content,
        'lines': lines
    })

@login_required
def inventory_alert(request):
    """库存预警分析视图 (支持历史存档)"""
    stores = Store.objects.filter(is_active=True)
    
    # 获取分类列表 (用于排除功能)
    categories = []
    if stores.exists():
        try:
            categories = pospal_api.query_categories(stores[0])
        except Exception as e:
            logger.error(f"获取分类失败: {e}")

    # 清理 7 天前的记录
    expiry_date = timezone.now() - timedelta(days=7)
    InventoryAnalysisRecord.objects.filter(created_at__lt=expiry_date).delete()

    # 获取最近记录列表
    recent_records = InventoryAnalysisRecord.objects.all()[:10]

    context = {
        'stores': stores,
        'categories': categories,
        'recent_records': recent_records,
        'time_range': 'today',
        'chain_days': 7,
        'forecast_days': 30,
        'lead_days': 5,
        'single_restock_days': 7,
    }

    # 处理复阅历史记录请求
    record_id = request.GET.get('record_id')
    if record_id:
        try:
            record = InventoryAnalysisRecord.objects.get(id=record_id)
            context.update(record.config_data) # 还原筛选条件
            context['analysis_mode'] = record.mode
            context['viewing_record'] = record
            
            if record.mode == 'single':
                context['results'] = record.result_snapshot
            else:
                context['chain_result'] = record.result_snapshot
            
            messages.info(request, f"正在复阅 {record.created_at.strftime('%m-%d %H:%M')} 的分析记录")
        except InventoryAnalysisRecord.DoesNotExist:
            messages.error(request, "记录不存在")

    if request.method == 'POST':
        mode = request.POST.get('analysis_mode', 'single')
        selected_store_ids = [int(sid) for id_list in request.POST.getlist('stores') for sid in (id_list if isinstance(id_list, list) else [id_list])]
        exclude_categories = request.POST.getlist('exclude_categories')
        
        # 记录本次分析配置
        analysis_config = {
            'selected_stores': selected_store_ids,
            'exclude_categories': exclude_categories,
        }

        if not selected_store_ids:
            messages.error(request, "请至少选择一家门店进行分析")
            return render(request, 'inventory/alert.html', context)

        try:
            result_to_save = None
            summary_text = ""
            store_names = list(Store.objects.filter(id__in=selected_store_ids).values_list('name', flat=True))
            store_summary = f"{store_names[0]}等{len(store_names)}店" if len(store_names) > 1 else store_names[0]

            if mode == 'single':
                time_range = request.POST.get('time_range', 'today')
                restock_days = int(request.POST.get('single_restock_days', 7))
                analysis_config.update({'time_range': time_range, 'single_restock_days': restock_days})
                
                store_results = []
                total_low_stock = 0
                for sid in selected_store_ids:
                    store = Store.objects.get(id=sid)
                    res = InventoryService.analyze_low_stock(store, time_range, exclude_categories, forecast_days=restock_days)
                    store_results.append(res)
                    total_low_stock += res.get('low_stock_count', 0)
                
                result_to_save = {
                    'stores': store_results,
                    'total_low_stock': total_low_stock,
                    'api_calls': pospal_api.QuotaManager.get_usage(selected_store_ids[0]) if selected_store_ids else 0
                }
                summary_text = f"{store_summary}: 共 {total_low_stock} 项预警"
                context['results'] = result_to_save
                
            else: # chain mode
                days = int(request.POST.get('chain_days', 7))
                forecast_days = int(request.POST.get('forecast_days', 30))
                lead_days = int(request.POST.get('lead_days', 5))
                analysis_config.update({'chain_days': days, 'forecast_days': forecast_days, 'lead_days': lead_days})
                
                chain_res = InventoryService.analyze_chain_inventory(selected_store_ids, days, forecast_days, lead_days, exclude_categories)
                result_to_save = chain_res
                summary_text = f"{store_summary}: 需补货 {chain_res['restock_count']} 项"
                context['chain_result'] = chain_res
            
            # 保存到数据库
            new_record = InventoryAnalysisRecord.objects.create(
                mode=mode,
                summary=summary_text,
                config_data=analysis_config,
                result_snapshot=result_to_save
            )
            context['viewing_record'] = new_record
            
            # 处理即时通知
            if request.POST.get('send_notify'):
                if mode == 'single':
                    InventoryService.send_low_stock_notification(result_to_save)
                else:
                    InventoryService.send_chain_restock_notification(result_to_save)
                messages.success(request, "分析完成并已发送通知")
            else:
                messages.success(request, "分析执行完成并已存档")
                
            # 刷新记录列表
            context['recent_records'] = InventoryAnalysisRecord.objects.all()[:10]
            context.update(analysis_config)
            context['analysis_mode'] = mode

        except Exception as e:
            logger.error(f"分析失败: {e}")
            messages.error(request, f"分析执行失败: {str(e)}")

    return render(request, 'inventory/alert.html', context)

@login_required
def send_inventory_notification(request):
    """发送单店预警通知 (支持从记录重发)"""
    record_id = request.GET.get('record_id')
    if record_id:
        try:
            record = InventoryAnalysisRecord.objects.get(id=record_id, mode='single')
            InventoryService.send_low_stock_notification(record.result_snapshot)
            messages.success(request, f"已基于 {record.created_at.strftime('%m-%d')} 的记录重发通知")
            return redirect(f"{reverse('inventory_alert')}?record_id={record_id}")
        except Exception as e:
            messages.error(request, f"发送失败: {e}")
            return redirect('inventory_alert')

    # 兼容 Session (旧逻辑)
    params = request.session.get('last_single_analysis')
    if not params:
        messages.error(request, "未找到之前的分析结果")
        return redirect('inventory_alert')
    
    try:
        store_results = []
        for sid in params['store_ids']:
            store = Store.objects.get(id=sid)
            res = InventoryService.analyze_low_stock(store, params['time_range'], params['exclude_categories'], forecast_days=params.get('single_restock_days', 7))
            store_results.append(res)
        InventoryService.send_low_stock_notification({'stores': store_results})
        messages.success(request, "通知已重新推送")
    except Exception as e:
        messages.error(request, f"推送失败: {str(e)}")
    return redirect('inventory_alert')

@login_required
def send_chain_notification(request):
    """发送连锁补货通知 (支持从记录重发)"""
    record_id = request.GET.get('record_id')
    if record_id:
        try:
            record = InventoryAnalysisRecord.objects.get(id=record_id, mode='chain')
            InventoryService.send_chain_restock_notification(record.result_snapshot)
            messages.success(request, f"已基于 {record.created_at.strftime('%m-%d')} 的记录重发补货通知")
            return redirect(f"{reverse('inventory_alert')}?record_id={record_id}")
        except Exception as e:
            messages.error(request, f"发送失败: {e}")
            return redirect('inventory_alert')

    params = request.session.get('last_chain_analysis')
    if not params:
        messages.error(request, "未找到之前的分析结果")
        return redirect('inventory_alert')
    
    try:
        chain_res = InventoryService.analyze_chain_inventory(params['store_ids'], params['days'], params['forecast_days'], params['exclude_categories'])
        InventoryService.send_chain_restock_notification(chain_res)
        messages.success(request, "连锁通知已重新推送")
    except Exception as e:
        messages.error(request, f"推送失败: {str(e)}")
    return redirect('inventory_alert')

def clerk_api_status(request): return JsonResponse({})


@login_required
def inventory_distribution(request):
    """查询商品在各店的库存分布 (仅限管理员)"""
    keyword = request.GET.get('keyword', '').strip()
    stores = Store.objects.filter(is_active=True)
    
    # 权限标志
    can_sync_live = True
    can_view_buy_price = True
    
    product_map = {}
    
    if keyword:
        for store in stores:
            inventory, _ = pospal_api.get_inventory(store, use_cache=True)
            cache_status = pospal_api.get_inventory_cache_status(store)
            refresh_time = cache_status.get('refresh_time')
            
            for p in inventory:
                name = str(p.get('name') or '')
                barcode = str(p.get('barcode') or '')
                if keyword.lower() in name.lower() or keyword.lower() in barcode.lower():
                    if barcode not in product_map:
                        product_map[barcode] = {
                            'name': name,
                            'barcode': barcode,
                            'store_data': []
                        }
                    
                    product_map[barcode]['store_data'].append({
                        'store_name': store.name,
                        'stock': p.get('stock', 0),
                        'sell_price': p.get('sellPrice'),
                        'customer_price': p.get('customerPrice'),
                        'buy_price': p.get('buyPrice'),
                        'refresh_time': refresh_time
                    })
    
    # 转换为列表并按商品名排序
    results = sorted(product_map.values(), key=lambda x: x['name'])[:50]
    
    return render(request, 'inventory/distribution.html', {
        'keyword': keyword,
        'results': results,
        'stores_count': stores.count(),
        'can_sync_live': can_sync_live,
        'can_view_buy_price': can_view_buy_price
    })

@login_required
def ajax_live_distribution(request):
    """AJAX: 获取某个条码在所有店的实时库存"""
    barcode = request.GET.get('barcode', '').strip()
    if not barcode:
        return JsonResponse({'error': '条码不能为空'}, status=400)
        
    stores = Store.objects.filter(is_active=True)
    live_results = []
    
    for store in stores:
        try:
            client = pospal_api.PospalClient(store)
            # 调用单品查询接口，不计入普通店员限额 (设为 admin_live，限额提高或不设)
            resp = client.request("/pospal-api2/openapi/v1/productOpenApi/queryProductByBarcode", 
                                {"appId": store.app_id, "barcode": barcode}, 
                                quota_action="admin_live", quota_limit=1000)
            
            if resp.is_success() and resp.data:
                product_data = resp.data
                stock = float(product_data.get('stock', 0))
                # 更新本地缓存 (方案B: 全字段同步)
                pospal_api.update_local_inventory_cache(store, [product_data])
                
                live_results.append({
                    'store_id': store.id,
                    'stock': stock,
                    'sell_price': product_data.get('sellPrice'),
                    'customer_price': product_data.get('customerPrice'),
                    'refresh_time': timezone.localtime(timezone.now()).strftime('%H:%M')
                })
        except Exception as e:
            logger.error(f"[{store.name}] 实时分部同步失败: {e}")
            
    return JsonResponse({'status': 'success', 'data': live_results})
