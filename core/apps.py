from django.apps import AppConfig


class CoreConfig(AppConfig):
    name = 'core'
    verbose_name = "核心业务"

    def ready(self):
        import core.signals
