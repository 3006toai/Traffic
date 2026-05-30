from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="index"),
    path("realtime/", views.realtime, name="realtime"),
    path("realtime/stream/", views.realtime_stream, name="realtime_stream"),
    path("realtime/stats/", views.realtime_stats, name="realtime_stats"),
    path("realtime/line/", views.realtime_line, name="realtime_line"),
    path("realtime/reset/", views.realtime_reset, name="realtime_reset"),
    path("realtime/csv-list/", views.csv_list, name="csv_list"),
    path("realtime/export-now/", views.realtime_export_now, name="realtime_export_now"),
    path("realtime/csv-download/<str:filename>/", views.csv_download, name="csv_download"),
]
