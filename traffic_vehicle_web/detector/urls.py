from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="index"),
    path("realtime/", views.realtime, name="realtime"),
    path("realtime/stream/", views.realtime_stream, name="realtime_stream"),
    path("realtime/stats/", views.realtime_stats, name="realtime_stats"),
    path("realtime/line/", views.realtime_line, name="realtime_line"),
    path("realtime/reset/", views.realtime_reset, name="realtime_reset"),
]
