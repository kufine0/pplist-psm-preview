import logging
import json
from datetime import datetime
from django.utils import timezone
from ..models import PurchaseOrder
from .. import api as pospal_api
from ..notifications import send_notification, render_template

logger = logging.getLogger(__name__)

class PurchaseService:
    @staticmethod
    def create_purchase_request(store, clerk, items, remarks=""):
        """第一阶段：店员创建进货申请（仅存本地，不调API）"""
        # 获取库存数据以补全单价和名称
        inventory_data, _ = pospal_api.get_inventory(store)
        product_map = {str(p.get('barcode')): p for p in inventory_data if p.get('barcode')}
        
        enriched_items = []
        total_amount = 0.0
        total_qty = 0
        
        for item in items:
            barcode = str(item.get('barcode') or '').strip()
            if not barcode: continue
                
            qty = int(item.get('unitQuantity') or 0)
            if qty <= 0: continue
                
            product = product_map.get(barcode, {})
            try:
                raw_price = product.get('buyPrice')
                price = round(float(raw_price), 4) if raw_price else 0.0
            except:
                price = 0.0
            
            name = product.get('name') or item.get('name') or barcode
            uid = product.get('uid')
            
            enriched_items.append({
                "barcode": barcode,
                "name": name,
                "unitQuantity": qty,
                "unitBuyPrice": price,
                "uid": uid
            })
            total_amount += price * qty
            total_qty += qty

        if not enriched_items:
            return False, "无有效的进货商品"

        # 创建本地记录，状态为待审核
        order_id = timezone.localtime(timezone.now()).strftime('REQ%Y%m%d%H%M%S')
        order = PurchaseOrder.objects.create(
            clerk=clerk,
            store=store,
            order_id=order_id,
            items=enriched_items,
            total_quantity=total_qty,
            total_amount=total_amount,
            remarks=remarks,
            status='pending'
        )
        
        # 发送待审批通知给管理员
        try:
            PurchaseService._send_request_notification(order)
        except Exception as e:
            logger.error(f"发送进货申请通知失败: {e}")
            
        return True, order

    @staticmethod
    def _send_request_notification(order):
        """发送进货申请通知给管理员"""
        now_str = timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')
        msg = render_template(
            "purchase_request",
            "📢 新的进货申请待审批\n\n🏪 门店: {store_name}\n👤 申请人: {clerk_name}\n💰 总金额: ¥{total_amount:.2f}\n⏰ 时间: {now_str}\n\n👉 请登录审批中心处理",
            store_name=order.store.name,
            clerk_name=order.clerk.name,
            total_amount=float(order.total_amount),
            now_str=now_str
        )
        send_notification(msg, event_type='purchase')

    @staticmethod
    def process_approval(purchase_id):
        """第二阶段：管理员审批通过，正式同步银豹"""
        try:
            order = PurchaseOrder.objects.get(id=purchase_id)
            if order.status != 'pending':
                return False, "订单状态不是待审核"

            # 构建 API 载荷
            api_items = []
            for i in order.items:
                pospal_item = {
                    "barcode": str(i['barcode']),
                    "unitQuantity": float(i['unitQuantity']),
                    "unitBuyPrice": float(i['unitBuyPrice'])
                }
                if i.get('uid'):
                    try: pospal_item["productUid"] = int(i['uid'])
                    except: pass
                api_items.append(pospal_item)

            # 调用银豹 API
            res = pospal_api.create_purchase_order(order.store, order.store.app_id, api_items, remarks=order.remarks)

            if res.get('status') == 'success':
                order.status = 'success'
                order.save()
                
                # 发送成功通知
                try:
                    PurchaseService._send_success_notification(order.store, order.clerk, order.items, order.remarks, float(order.total_amount))
                except Exception as e:
                    logger.error(f"进货成功通知发送失败: {e}")
                return True, "进货单已成功同步至银豹"
            else:
                error_msg = "; ".join(res.get('messages', ['银豹接口返回失败']))
                return False, f"银豹同步失败: {error_msg}"
        except Exception as e:
            logger.error(f"审批进货单失败: {e}")
            return False, str(e)

    @staticmethod
    def process_rejection(purchase_id):
        """管理员驳回申请"""
        try:
            order = PurchaseOrder.objects.get(id=purchase_id)
            order.status = 'rejected'
            order.save()
            return True, "已驳回申请"
        except:
            return False, "单据不存在"

    @staticmethod
    def _send_success_notification(store, clerk, items, remarks, total_amount=0.0):
        from django.utils import timezone
        # 渲染每一行
        items_lines = []
        for item in items:
            line = render_template(
                "purchase_item",
                "• {name} x{quantity}",
                name=item.get('name') or item.get('barcode'),
                quantity=item.get('unitQuantity')
            )
            items_lines.append(line)
            
        items_str = "\n".join(items_lines)
        now_str = timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')
        
        # 渲染主模板
        notify_text = render_template(
            "purchase_success_main",
            "📦 进货单来啦！\n\n🏪 店铺: {store_name}\n👤 店员: {clerk_name}\n⏰ 时间: {now_str}\n\n📝 商品清单:\n{items_str}\n\n💰 总金额: ¥{total_amount:.2f}\n📋 备注: {remarks}\n\n✅ 请及时确认收货~",
            store_name=store.name,
            clerk_name=clerk.name,
            now_str=now_str,
            items_str=items_str,
            total_amount=total_amount,
            remarks=remarks or '无'
        )
        send_notification(notify_text, event_type='purchase')
