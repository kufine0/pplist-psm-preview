from django.db import models
from django.contrib.auth.models import User


class Store(models.Model):
    """店铺配置"""
    name = models.CharField(max_length=100, verbose_name="店铺名称")
    app_id = models.CharField(max_length=64, unique=True, verbose_name="App ID")
    app_key = models.CharField(max_length=64, verbose_name="App Key")
    is_active = models.BooleanField(default=True, verbose_name="是否启用")
    can_login = models.BooleanField(default=True, verbose_name="允许登录")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "店铺"
        verbose_name_plural = "店铺"

    def __str__(self):
        return self.name


class NotificationConfig(models.Model):
    """通知配置"""
    CHANNEL_CHOICES = [
        ('telegram', 'Telegram'),
        ('dingtalk', '钉钉'),
    ]
    channel = models.CharField(max_length=20, choices=CHANNEL_CHOICES, verbose_name="通知渠道")
    bot_token = models.CharField(max_length=100, blank=True, verbose_name="Bot Token")
    chat_id = models.CharField(max_length=50, blank=True, verbose_name="Chat ID")
    webhook = models.URLField(max_length=200, blank=True, verbose_name="Webhook URL")
    secret = models.CharField(max_length=100, blank=True, verbose_name="密钥")
    is_active = models.BooleanField(default=True, verbose_name="是否启用")
    
    # 通知开关
    notify_admin_login = models.BooleanField(default=True, verbose_name="管理员登录通知")
    notify_clerk_login = models.BooleanField(default=True, verbose_name="店员登录通知")
    notify_correction = models.BooleanField(default=True, verbose_name="库存校正单通知")
    notify_purchase = models.BooleanField(default=True, verbose_name="进货单通知")
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "通知配置"
        verbose_name_plural = "通知配置"

    def __str__(self):
        return f"{self.get_channel_display()}"


class Clerk(models.Model):
    """店员"""
    job_number = models.CharField(max_length=20, unique=True, verbose_name="工号")
    name = models.CharField(max_length=50, verbose_name="姓名")
    password = models.CharField(max_length=128, verbose_name="密码")
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name='clerks', verbose_name="所属门店")
    is_active = models.BooleanField(default=True, verbose_name="是否启用")
    can_view_price = models.BooleanField(default=False, verbose_name="能否查看价格")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "店员"
        verbose_name_plural = "店员"
        ordering = ['store', 'job_number']

    def __str__(self):
        return f"{self.name} ({self.job_number}) - {self.store.name}"


class PurchaseOrder(models.Model):
    """进货单记录"""
    clerk = models.ForeignKey(Clerk, on_delete=models.CASCADE, related_name='purchase_orders', verbose_name="店员")
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name='purchase_orders', verbose_name="门店")
    order_id = models.CharField(max_length=50, verbose_name="订单ID")
    items = models.JSONField(verbose_name="商品明细")
    total_quantity = models.IntegerField(default=0, verbose_name="总数量")
    total_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0, verbose_name="总金额")
    image = models.ImageField(upload_to='purchase_images/%Y/%m/', blank=True, null=True, verbose_name="图片")
    remarks = models.TextField(blank=True, verbose_name="备注")
    STATUS_CHOICES = [
        ('pending', '已提交'),
        ('success', '成功'),
        ('rejected', '已驳回'),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', verbose_name="状态")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")

    @property
    def items_json(self):
        import json
        return json.dumps(self.items, ensure_ascii=False)

    class Meta:

        verbose_name = "进货单"
        verbose_name_plural = "进货单"
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.store.name} - {self.order_id} - {self.created_at.strftime('%Y-%m-%d %H:%M')}"


class SystemSettings(models.Model):
    """系统配置"""
    log_directory = models.CharField(
        max_length=200,
        blank=True,
        verbose_name="日志文件目录",
        help_text="例如: /var/log/ppl 或 logs"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "系统配置"
        verbose_name_plural = "系统配置"

    def __str__(self):
        return f"日志目录: {self.log_directory or '未设置'}"


class LowStockAlert(models.Model):
    """低库存预警记录"""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name='low_stock_alerts')
    product_barcode = models.CharField(max_length=50)
    product_name = models.CharField(max_length=100)
    current_stock = models.IntegerField()
    min_stock = models.IntegerField()
    threshold = models.IntegerField()
    time_range = models.CharField(max_length=50)
    is_sent = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "低库存预警"
        verbose_name_plural = "低库存预警"
        ordering = ['-created_at', 'store', 'current_stock']

    def __str__(self):
        return f"{self.store.name} - {self.product_name} (库存:{self.current_stock})"


class InventoryCorrection(models.Model):
    """库存校正记录"""
    STATUS_CHOICES = [
        ('pending', '待确认'),
        ('approved', '已确认'),
        ('rejected', '已驳回'),
        ('partially_approved', '部分成功'),
    ]
    
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name='inventory_corrections', verbose_name="门店")
    clerk = models.ForeignKey(Clerk, on_delete=models.CASCADE, related_name='inventory_corrections', verbose_name="提交店员")
    items = models.JSONField(verbose_name="校正商品列表", help_text="[{'barcode': 'xxx', 'name': '商品A', 'old_stock': 10, 'new_stock': 15, 'uid': 银豹UID, 'status': 'success/error', 'error_msg': '...'}]")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', verbose_name="状态")
    remarks = models.TextField(blank=True, verbose_name="店员备注")
    reject_reason = models.TextField(blank=True, verbose_name="驳回原因")
    is_live_checked = models.BooleanField(default=False, verbose_name="是否已核对实时库存")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="提交时间")
    approved_at = models.DateTimeField(auto_now=True, verbose_name="处理时间")

    class Meta:
        verbose_name = "库存校正"
        verbose_name_plural = "库存校正"
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.store.name} - {self.clerk.name} - {self.get_status_display()} - {self.created_at.strftime('%Y-%m-%d %H:%M')}"


class InventoryAnalysisRecord(models.Model):
    """库存分析历史记录"""
    MODE_CHOICES = [
        ('single', '单店分析'),
        ('chain', '连锁分析'),
    ]
    
    mode = models.CharField(max_length=10, choices=MODE_CHOICES, verbose_name="分析模式")
    summary = models.CharField(max_length=255, verbose_name="结果摘要")
    config_data = models.JSONField(verbose_name="分析配置参数")
    result_snapshot = models.JSONField(verbose_name="分析结果快照")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="分析时间")

    class Meta:
        verbose_name = "库存分析记录"
        verbose_name_plural = "库存分析记录"
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.get_mode_display()} - {self.created_at.strftime('%Y-%m-%d %H:%M')}"


class NotificationTemplate(models.Model):
    """通知模板配置"""
    code = models.CharField(max_length=50, unique=True, verbose_name="模板代码")
    name = models.CharField(max_length=100, verbose_name="模板名称")
    content = models.TextField(verbose_name="模板内容")
    description = models.TextField(blank=True, verbose_name="变量说明")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "通知模板"
        verbose_name_plural = "通知模板"

    def __str__(self):
        return f"{self.name} ({self.code})"
