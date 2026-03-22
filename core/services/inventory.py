import math
import logging
from collections import defaultdict
from typing import List, Dict, Optional, Set
from datetime import datetime, timedelta
from django.utils import timezone
from ..models import Store, LowStockAlert
from .. import api as pospal_api

from ..notifications import send_notification, render_template

logger = logging.getLogger(__name__)

class InventoryService:
    @staticmethod
    def send_low_stock_notification(results: Dict):
        """发送单店低库存预警通知"""
        stores_data = results.get('stores', [])
        for store_res in stores_data:
            if store_res.get('status') == 'success' and store_res.get('items'):
                total_items = len(store_res['items'])
                # 将限制提高到 20 条
                items = store_res['items'][:20]
                
                # 渲染每一行
                items_lines = []
                for i in items:
                    line = render_template(
                        "low_stock_item",
                        "• {name} (剩{stock:.0f}/日销{daily_avg}/需补{restock_qty})",
                        name=i['name'], stock=i['stock'], daily_avg=i['daily_avg'], restock_qty=i.get('restock_qty', 0)
                    )
                    items_lines.append(line)
                
                items_str = "\n".join(items_lines)
                if total_items > 20:
                    items_str += f"\n...等共{total_items}项"
                
                # 渲染主模板，补齐 low_stock_count 变量
                msg = render_template(
                    "low_stock_main",
                    "⚠️ 库存预警: {store_name}\n📅 参考周期: {time_label}\n\n以下商品销量已超过结存:\n{items_str}",
                    store_name=store_res['store_name'],
                    time_label=store_res['time_label'],
                    items_str=items_str,
                    low_stock_count=total_items
                )
                
                send_notification(msg)

    @staticmethod
    def send_chain_restock_notification(chain_result: Dict):
        """发送连锁补货建议通知"""
        total_items = chain_result.get('restock_count', 0)
        items = chain_result.get('restock_items', [])[:20]
        if not items: return
        
        # 渲染每一行
        items_lines = []
        for i in items:
            line = render_template(
                "chain_restock_item",
                "• {name} (存{total_stock}/补{restock})",
                name=i['name'], total_stock=int(i['total_stock']), restock=int(i['restock'])
            )
            items_lines.append(line)
            
        items_str = "\n".join(items_lines)
        if total_items > 20:
            items_str += f"\n...等共{total_items}项"
            
        # 渲染主模板
        msg = render_template(
            "chain_restock_main",
            "🔗 连锁补货汇总建议\n📅 {time_label}\n\n急需补货商品 TOP20:\n{items_str}",
            time_label=chain_result['time_label'],
            items_str=items_str,
            restock_count=total_items
        )
            
        send_notification(msg)
    @staticmethod
    def get_sold_barcodes(sales_data: List) -> Set[str]:
        """从销售数据中提取所有涉及的条码"""
        barcodes = set()
        for ticket in sales_data:
            for item in ticket.get('items', []):
                bc = item.get('productBarcode')
                if bc: barcodes.add(str(bc))
        return barcodes

    @staticmethod
    def get_sold_quantities(sales_data: List) -> Dict[str, float]:
        """统计各条码的销售总量 (排除反结账/作废单，计算净销量)"""
        totals = defaultdict(float)
        for ticket in sales_data:
            # 排除银豹标记为无效(反结账)的订单
            if ticket.get('invalid') == 1:
                continue
                
            for item in ticket.get('items', []):
                bc = item.get('productBarcode')
                if bc: 
                    # 累加数量。退货在银豹API中通常为负数，累加后自动实现对冲，得出净销量
                    totals[str(bc)] += float(item.get('quantity', 0))
        return dict(totals)

    @staticmethod
    def analyze_low_stock(store: Store, time_range: str = "today", exclude_categories: List[str] = None, forecast_days: int = 7) -> Dict:
        """分析单店低库存 (逻辑: 日均销量 × 参考天数 > 当前库存)"""
        start, end, label = pospal_api.get_time_range_from_mode(time_range)
        sales = pospal_api.query_sales(store, start, end)
        inventory, _ = pospal_api.get_inventory(store)
        
        sold_qtys = InventoryService.get_sold_quantities(sales)
        inv_map = {str(p['barcode']): p for p in inventory if p.get('barcode')}
        
        # 计算参考天数（用于算日均销量）
        start_dt = datetime.strptime(start, "%Y-%m-%d %H:%M:%S")
        end_dt = datetime.strptime(end, "%Y-%m-%d %H:%M:%S")
        span_days = max((end_dt.date() - start_dt.date()).days + 1, 1)

        exclude_set = set(exclude_categories or [])
        low_stock_list = []
        for barcode, sold_qty in sold_qtys.items():
            product = inv_map.get(barcode)
            if not product or product.get('noStock') in [1, '1']: continue
            
            # 过滤排除的分类
            cat_uid = str(product.get('categoryUid', ''))
            if cat_uid in exclude_set: continue
            
            current_stock = float(product.get('stock', 0))
            daily_avg = sold_qty / span_days
            forecast = daily_avg * forecast_days  # 预测自定义周期的需求
            if forecast > current_stock:
                restock_qty = math.ceil(forecast - current_stock)
                low_stock_list.append({
                    'barcode': barcode,
                    'name': product.get('name'),
                    'stock': current_stock,
                    'sold_qty': round(sold_qty, 1),
                    'daily_avg': round(daily_avg, 1),
                    'forecast': round(forecast),
                    'restock_qty': restock_qty,
                    'category_uid': cat_uid,
                })
        
        return {
            'store_id': store.id,
            'store_name': store.name,
            'items': sorted(low_stock_list, key=lambda x: x['stock']),
            'low_stock_count': len(low_stock_list),
            'time_label': label,
            'span_days': span_days,
            'status': 'success' if sold_qtys else 'no_sales'
        }

    @staticmethod
    def analyze_chain_inventory(store_ids: List[int], days: int = 7, forecast_days: int = 30, lead_days: int = 5, exclude_categories: List[str] = None) -> Dict:
        """连锁店汇总分析 (总库存 vs 备货天数+货流天数的预测需求)"""
        stores = Store.objects.filter(id__in=store_ids, is_active=True)
        all_data = defaultdict(lambda: {'name': '', 'total_stock': 0.0, 'total_sold': 0.0})
        
        local_now = timezone.localtime(timezone.now())
        start = (local_now - timedelta(days=days)).strftime("%Y-%m-%d 00:00:00")
        end = local_now.strftime("%Y-%m-%d 23:59:59")
        exclude_set = set(exclude_categories or [])

        for store in stores:
            inv, _ = pospal_api.get_inventory(store)
            sales = pospal_api.query_sales(store, start, end)
            sold_map = InventoryService.get_sold_quantities(sales)
            
            for p in inv:
                bc = str(p.get('barcode'))
                if not bc or p.get('noStock') in [1, '1']: continue
                
                # 过滤排除的分类
                if str(p.get('categoryUid', '')) in exclude_set: continue
                
                all_data[bc]['name'] = str(p.get('name', ''))
                all_data[bc]['total_stock'] = float(all_data[bc]['total_stock']) + float(p.get('stock', 0))
            
            for bc, qty in sold_map.items():
                if bc in all_data: # 仅统计未被过滤的商品销量
                    all_data[bc]['total_sold'] = float(all_data[bc]['total_sold']) + float(qty)

        # 计算补货建议：备货天数 + 货流天数
        total_cover_days = forecast_days + lead_days
        restock_items = []
        for bc, data in all_data.items():
            total_sold = float(data['total_sold'])
            total_stock = float(data['total_stock'])
            
            if total_sold <= 0: continue
            
            daily_avg = total_sold / days
            forecast = daily_avg * total_cover_days  # 备货天数 + 货流天数
            if forecast > total_stock:
                restock_items.append({
                    'barcode': bc,
                    'name': data['name'],
                    'total_stock': total_stock,
                    'total_sold': total_sold,
                    'daily_avg': round(daily_avg, 2),
                    'forecast': round(forecast),
                    'restock': int(round(forecast - total_stock))
                })

        return {
            'store_count': stores.count(),
            'time_label': f"过去{days}天销售 -> 备货{forecast_days}天+货流{lead_days}天",
            'days': days,
            'forecast_days': forecast_days,
            'lead_days': lead_days,
            'total_cover_days': total_cover_days,
            'total_products': len(all_data),
            'restock_count': len(restock_items),
            'restock_items': sorted(restock_items, key=lambda x: x['restock'], reverse=True)[:100]
        }
