from django.core.management.base import BaseCommand
from core.models import Store
from core.services.inventory import InventoryService


class Command(BaseCommand):
    help = '分析低库存商品并发送预警通知'

    def add_arguments(self, parser):
        parser.add_argument(
            '--stores',
            type=str,
            help='店铺ID列表，逗号分隔，如: 1,2,3'
        )
        parser.add_argument(
            '--threshold',
            type=int,
            default=5,
            help='预警阈值，库存<=此值时触发预警 (默认: 5)'
        )
        parser.add_argument(
            '--time-range',
            type=str,
            default='today',
            choices=['today', 'yesterday', 'week', 'month'],
            help='时间范围: today, yesterday, week, month (默认: today)'
        )
        parser.add_argument(
            '--no-notify',
            action='store_true',
            help='不发送通知，只显示分析结果'
        )

    def handle(self, *args, **options):
        store_ids = options.get('stores')
        threshold = options['threshold']
        time_range = options['time_range']
        send_notify = not options['no_notify']

        if store_ids:
            store_id_list = [int(s.strip()) for s in store_ids.split(',') if s.strip().isdigit()]
            stores = Store.objects.filter(id__in=store_id_list, is_active=True)
        else:
            stores = Store.objects.filter(is_active=True)

        if not stores.exists():
            self.stdout.write(self.style.ERROR('没有找到活跃的店铺'))
            return

        self.stdout.write(f"将分析 {stores.count()} 家店铺...")
        self.stdout.write(f"预警阈值: {threshold}")
        self.stdout.write(f"时间范围: {time_range}")
        self.stdout.write(f"发送通知: {'是' if send_notify else '否'}")
        self.stdout.write('')

        try:
            results = InventoryService.analyze_and_notify(
                store_ids=[s.id for s in stores],
                threshold=threshold,
                time_range=time_range,
                send_notify=send_notify
            )

            self.stdout.write('')
            self.stdout.write(self.style.SUCCESS('=== 分析完成 ==='))
            self.stdout.write(f"分析门店数: {len(results['stores'])}")
            self.stdout.write(f"低库存商品总数: {results['total_low_stock']}")
            self.stdout.write(f"API 调用次数: {results['api_calls']}")
            
            if send_notify:
                self.stdout.write(f"通知发送次数: {results['notifications_sent']}")

            self.stdout.write('')
            self.stdout.write('各店铺详情:')
            for store_result in results['stores']:
                status_icon = '✓' if store_result['status'] == 'success' else '✗'
                self.stdout.write(
                    f"  {status_icon} {store_result['store_name']}: "
                    f"{store_result['low_stock_count']} 个低库存"
                )

        except Exception as e:
            self.stdout.write(self.style.ERROR(f'分析失败: {e}'))
