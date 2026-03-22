import logging
from datetime import datetime
from ..models import InventoryCorrection
from .. import api as pospal_api

from ..notifications import send_notification, render_template

logger = logging.getLogger(__name__)

class CorrectionService:
    @staticmethod
    def create_correction(store, clerk, items, remarks=""):
        """创建校正申请"""
        correction = InventoryCorrection.objects.create(
            store=store,
            clerk=clerk,
            items=items,
            status='pending',
            remarks=remarks
        )
        
        # 发送通知
        try:
            CorrectionService._send_notification(correction)
        except Exception as e:
            logger.error(f"发送校正申请通知失败: {e}")
            
        return correction

    @staticmethod
    def _send_notification(correction):
        """发送校正申请通知给管理员"""
        from django.utils import timezone
        # 渲染每一行
        items_lines = []
        for item in correction.items:
            line = render_template(
                "correction_item",
                "• {name} : {old_stock} -> {new_stock}",
                name=item.get('name'), old_stock=item.get('old_stock'), new_stock=item.get('new_stock')
            )
            items_lines.append(line)
        
        items_str = "\n".join(items_lines)
        now_str = timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')
        
        # 渲染主模板
        msg = render_template(
            "correction_new",
            "⚖️ 新的库存校正申请！\n\n🏪 店铺: {store_name}\n👤 店员: {clerk_name}\n⏰ 时间: {now_str}\n\n📝 校正明细:\n{items_str}\n\n📋 备注: {remarks}\n\n👉 请前往后台审批",
            store_name=correction.store.name,
            clerk_name=correction.clerk.name,
            now_str=now_str,
            items_str=items_str,
            remarks=correction.remarks or '无'
        )
        send_notification(msg, event_type='correction')

    @staticmethod
    def process_approval(correction_id):
        """处理审批执行同步"""
        try:
            correction = InventoryCorrection.objects.get(id=correction_id)
        except InventoryCorrection.DoesNotExist:
            return False, "记录不存在"

        if correction.status not in ['pending', 'partially_approved']:
            return False, f"当前状态 {correction.get_status_display()} 不允许执行同步"

        if not correction.is_live_checked:
            return False, "请先执行实时库存核对再确认执行"

        items = correction.items
        success_count = 0
        error_count = 0
        successful_updates = []
        
        for item in items:
            # 跳过已成功的
            if item.get('status') == 'success':
                success_count += 1
                continue
            
            uid = item.get('uid')
            new_stock = item.get('new_stock')
            
            if not uid or new_stock is None:
                item['status'] = 'error'
                item['error_msg'] = '缺少 UID 或目标库存值'
                error_count += 1
                continue

            # 调用 API
            res = pospal_api.update_product_info(correction.store, uid, stock=new_stock)
            
            if res.get('status') == 'success':
                item['status'] = 'success'
                item['error_msg'] = ''
                success_count += 1
                # 记录同步成功的项用于更新本地缓存
                successful_updates.append({'uid': uid, 'stock': new_stock})
            else:
                item['status'] = 'error'
                item['error_msg'] = "; ".join(res.get('messages', ['未知错误']))
                error_count += 1

        # 如果有成功的项，同步更新本地库存缓存
        if successful_updates:
            pospal_api.update_local_inventory_cache(correction.store, successful_updates)

        # 更新整体状态
        correction.items = items
        if error_count == 0:
            correction.status = 'approved'
        elif success_count > 0:
            correction.status = 'partially_approved'
        else:
            correction.status = 'pending' # 全失败则回滚到 pending
            
        correction.save()
        return True, f"执行完毕: {success_count} 成功, {error_count} 失败"

    @staticmethod
    def reject(correction_id, reason=""):
        """驳回申请"""
        try:
            correction = InventoryCorrection.objects.get(id=correction_id)
            correction.status = 'rejected'
            correction.reject_reason = reason
            correction.save()
            return True, "已驳回"
        except Exception as e:
            return False, str(e)
