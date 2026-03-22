from django.core.management.base import BaseCommand
from core.models import Store
from core import api as pospal_api


class Command(BaseCommand):
    help = '刷新店铺库存缓存'

    def add_arguments(self, parser):
        parser.add_argument(
            '--stores',
            type=str,
            help='店铺ID列表，逗号分隔，如: 1,2,3'
        )

    def handle(self, *args, **options):
        store_ids = options.get('stores')

        if store_ids:
            store_id_list = [int(s.strip()) for s in store_ids.split(',') if s.strip().isdigit()]
            stores = Store.objects.filter(id__in=store_id_list, is_active=True)
        else:
            stores = Store.objects.filter(is_active=True)

        if not stores.exists():
            self.stdout.write(self.style.ERROR('没有找到活跃的店铺'))
            return

        self.stdout.write(f"将刷新 {stores.count()} 家店铺的库存缓存...')
        
        success = 0
        failed = 0
        
        for store in stores:
            try:
                pospal_api.refresh_inventory_cache(store)
                self.stdout.write(f"  ✓ {store.name} - 刷新成功")
                success += 1
            except Exception as e:
                self.stdout.write(f"  ✗ {store.name} - 刷新失败: {e}")
                failed += 1

        self.stdout.write('')
        self.stdout.write(f"完成: {success} 成功, {failed} 失败")
