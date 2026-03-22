from django.contrib import admin
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django import forms
from django.shortcuts import render, redirect
from django.core.cache import cache
import time
from .models import Store, NotificationConfig, Clerk, PurchaseOrder, SystemSettings, InventoryCorrection, NotificationTemplate
from . import api as pospal_api
import os


class ClerkAdminForm(forms.ModelForm):
    """店员表单 - 支持修改密码"""
    new_password = forms.CharField(
        label='新密码',
        widget=forms.PasswordInput(),
        required=False,
        help_text='留空则不修改密码'
    )

    class Meta:
        model = Clerk
        fields = '__all__'

    def save(self, commit=True):
        clerk = super().save(commit=False)
        new_password = self.cleaned_data.get('new_password')
        if new_password:
            clerk.password = new_password
        if commit:
            clerk.save()
        return clerk


@admin.register(Store)
class StoreAdmin(admin.ModelAdmin):
    list_display = ['name', 'app_id', 'is_active', 'can_login', 'created_at']
    list_filter = ['is_active', 'can_login']
    search_fields = ['name', 'app_id']
    list_editable = ['is_active', 'can_login']
    change_list_template = 'admin/store_changelist.html'

    def get_urls(self):
        from django.urls import path
        urls = super().get_urls()
        urls.insert(0, path('cache/', self.admin_site.admin_view(self.cache_view), name='cache'))
        urls.insert(0, path('logs/', self.admin_site.admin_view(self.logs_view), name='logs'))
        return urls

    def cache_view(self, request):
        if request.method == 'POST':
            store_id = request.POST.get('store_id')
            store = Store.objects.get(id=store_id)
            products = pospal_api.refresh_inventory_cache(store)
            self.message_user(request, f"库存缓存已刷新，共 {len(products)} 个商品")
            return redirect('admin:core_store_changelist')

        stores = Store.objects.all()
        cache_status = pospal_api.get_all_inventory_cache_status()
        return render(request, 'admin/cache.html', {
            'stores': stores,
            'cache_status': cache_status,
        })

    def logs_view(self, request):
        from .models import SystemSettings
        from django.conf import settings as django_settings
        settings = SystemSettings.objects.first()
        log_dir = settings.log_directory if settings and settings.log_directory else django_settings.LOG_DIR
        
        log_files = [
            f'{log_dir}/app.log',
            f'{log_dir}/error.log',
        ]
        tail_lines = request.GET.get('lines', '100')

        content = ""
        found = False
        for log_file in log_files:
            if os.path.exists(log_file):
                found = True
                content += f"\n=== {log_file} ===\n"
                try:
                    with open(log_file, 'r') as f:
                        lines = f.readlines()
                        try:
                            n = int(tail_lines)
                        except ValueError:
                            n = 100
                        recent = lines[-n:] if len(lines) > n else lines
                        content += ''.join(reversed(recent))
                except PermissionError:
                    content += "无权限读取\n"
                except Exception as e:
                    content += f"读取失败: {str(e)}\n"

        if not found:
            content = "日志文件不存在，请检查服务器配置"

        return render(request, 'admin/logs.html', {
            'log_content': content,
            'lines': tail_lines,
        })


@admin.register(Clerk)
class ClerkAdmin(admin.ModelAdmin):
    form = ClerkAdminForm
    list_display = ['job_number', 'name', 'store', 'is_active', 'can_view_price', 'created_at']
    list_filter = ['is_active', 'can_view_price', 'store']
    search_fields = ['job_number', 'name']
    list_editable = ['is_active', 'can_view_price']
    readonly_fields = ['created_at', 'updated_at']

    fieldsets = (
        ('基本信息', {
            'fields': ('job_number', 'name', 'store')
        }),
        ('权限', {
            'fields': ('is_active',)
        }),
        ('密码', {
            'fields': ('new_password',),
            'classes': ('collapse',)
        }),
        ('其他', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',)
        }),
    )


@admin.register(NotificationConfig)
class NotificationConfigAdmin(admin.ModelAdmin):
    list_display = ['channel', 'is_active']
    list_filter = ['channel', 'is_active']


@admin.register(SystemSettings)
class SystemSettingsAdmin(admin.ModelAdmin):
    list_display = ['log_directory', 'updated_at']
    fieldsets = (
        ('日志配置', {
            'fields': ('log_directory',)
        }),
    )


@admin.register(PurchaseOrder)
class PurchaseOrderAdmin(admin.ModelAdmin):
    list_display = ['order_id', 'store', 'clerk', 'total_quantity', 'total_amount', 'created_at']
    list_filter = ['store', 'created_at']
    search_fields = ['order_id', 'store__name']
    readonly_fields = ['created_at']
    fieldsets = (
        ('基本信息', {
            'fields': ('order_id', 'store', 'clerk', 'total_quantity', 'total_amount')
        }),
        ('图片', {
            'fields': ('image',)
        }),
        ('其他', {
            'fields': ('remarks', 'status', 'created_at')
        }),
    )


@admin.register(InventoryCorrection)
class InventoryCorrectionAdmin(admin.ModelAdmin):
    list_display = ['store', 'clerk', 'status', 'created_at']
    list_filter = ['status', 'store', 'created_at']
    search_fields = ['store__name', 'clerk__name', 'remarks']
    readonly_fields = ['created_at', 'approved_at']
    actions = ['confirm_delete']

    def confirm_delete(self, request, queryset):
        if request.POST.get('confirmed'):
            count = queryset.count()
            queryset.delete()
            self.message_user(request, f'已删除 {count} 条校正记录')
            return redirect('admin:core_inventorycorrection_changelist')
        
        return render(request, 'admin/confirm_delete_corrections.html', {
            'queryset': queryset,
            'action_checkbox_name': ACTION_CHECKBOX_NAME,
        })
    
    confirm_delete.short_description = '确认删除选中的校正记录'


@admin.register(NotificationTemplate)
class NotificationTemplateAdmin(admin.ModelAdmin):
    list_display = ['name', 'code', 'updated_at']
    search_fields = ['name', 'code', 'content']
    readonly_fields = ['updated_at']
    fieldsets = (
        ('模板基本信息', {
            'fields': ('name', 'code')
        }),
        ('内容配置', {
            'fields': ('content', 'description')
        }),
        ('其他', {
            'fields': ('updated_at',)
        }),
    )
