from django.urls import path
from . import views

urlpatterns = [
    # 管理员端
    path('', views.dashboard, name='dashboard'),
    path('login/', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
    path('cache/', views.cache_management, name='cache_management'),
    path('cache/ajax/refresh-single/', views.ajax_refresh_single_cache, name='ajax_refresh_single_cache'),
    path('logs/', views.log_viewer, name='log_viewer'),
    path('inventory/alert/', views.inventory_alert, name='inventory_alert'),
    path('inventory/notify/single/', views.send_inventory_notification, name='send_inventory_notification'),
    path('inventory/notify/chain/', views.send_chain_notification, name='send_chain_notification'),
    
    # 库存校正管理 (管理员)
    path('correction/list/', views.admin_correction_list, name='admin_correction_list'),
    path('correction/ajax/live-stock/', views.admin_get_live_stock, name='admin_get_live_stock'),
    path('correction/ajax/mark-checked/', views.admin_mark_correction_checked, name='admin_mark_correction_checked'),

    # 店员端
    path('clerk/', views.clerk_dashboard, name='clerk_dashboard'),
    path('clerk/login/', views.clerk_login, name='clerk_login'),
    path('clerk/logout/', views.clerk_logout, name='clerk_logout'),
    path('clerk/purchase/', views.clerk_create_purchase, name='clerk_create_purchase'),
    path('clerk/correction/', views.clerk_create_correction, name='clerk_create_correction'),
    
    # 店员端 AJAX
    path('clerk/ajax/search-products/', views.clerk_search_products, name='clerk_search_products'),
    path('clerk/ajax/search-barcode/', views.clerk_search_by_barcode, name='clerk_search_by_barcode'),
    path('clerk/ajax/live-stock/', views.clerk_get_live_stock, name='clerk_get_live_stock'),
    path('clerk/ajax/live-stock-compat/', views.clerk_get_live_stock, name='clerk_ajax_get_stock'),
    path('clerk/ajax/submit-correction/', views.clerk_submit_correction, name='clerk_submit_correction'),
    path('clerk/correction/history/', views.clerk_correction_history, name='clerk_correction_history'),
    path('clerk/inventory/distribution/', views.clerk_inventory_distribution, name='clerk_inventory_distribution'),
    path('clerk/ajax/live-distribution/', views.clerk_ajax_live_distribution, name='clerk_ajax_live_distribution'),

    # 兼容旧路径/备用
    path('inventory/cache/', views.inventory_cache, name='inventory_cache'),
    path('inventory/distribution/', views.inventory_distribution, name='inventory_distribution'),
    path('inventory/ajax/live-distribution/', views.ajax_live_distribution, name='ajax_live_distribution'),
]
