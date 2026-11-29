from django.apps import AppConfig


class MarketplaceLinkConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "marketplace_link"
    verbose_name = "EasyFix Marketplace add-on"

    def ready(self):
        from . import signals

        signals.connect()
