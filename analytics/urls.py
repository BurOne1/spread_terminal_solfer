from django.urls import path

from . import views
from . import scores

urlpatterns = [
    path("scores/", scores.scores_page, name="contract-scores"),
    path("api/scores/", scores.scores_json, name="contract-scores-json"),
    path("analytics/", views.page, name="analytics"),
    path("api/analytics/", views.analytics_json, name="analytics-json"),
    path("api/analytics/contracts/", views.contracts_json, name="analytics-contracts"),
    path("api/analytics/export.xlsx", views.analytics_xlsx, name="analytics-xlsx"),
]
