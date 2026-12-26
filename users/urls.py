from django.urls import include, path
from . import views
from . import application_views

urlpatterns = [
    path('', include('users.workspace_urls')),
    path('apply/', application_views.interest, name='workspace_interest'),
    path('apply/applications/', application_views.applications, name='workspace_applications'),
    path('apply/applications/<uuid:application_id>/', application_views.application_detail, name='workspace_application'),
    path('apply/applications/<uuid:application_id>/payment-qr/', application_views.application_payment_qr, name='workspace_application_qr'),
    path('platform/applications/', application_views.platform_applications, name='platform_applications'),
    path('platform/applications/<uuid:application_id>/verify-manual/', application_views.verify_manual_application_payment, name='verify_manual_application_payment'),
    path('platform/applications/<uuid:application_id>/reset-manual/', application_views.reset_manual_application_payment, name='reset_manual_application_payment'),
    path('platform/applications/<uuid:application_id>/grant/', application_views.grant_application_access, name='grant_application_access'),
    path('privacy/', views.privacy_policy, name='privacy_policy'),
    path('health/', views.health, name='health'),
    path('', views.index, name='index'),
    path('access-denied/', views.access_denied, name='access_denied'),
    path('submit-patient-details/', views.submit_patient_details, name='submit_patient_details'),
    path('submit-patient-details/saved/<uuid:submission_id>/', views.submission_success, name='submission_success'),
    path('doctor/compare/', views.comparison, name='comparison'),
    path('doctor/recent/', views.recent_visits, name='recent_visits'),
    path('doctor/', views.doctor_search, name='doctor_search'),
    path('doctor/visits/<int:visit_id>/', views.visit_detail, name='visit_detail'),
    path('photos/<uuid:photo_id>/', views.private_photo, name='private_photo'),
    path('photos/<uuid:photo_id>/thumbnail/', views.private_photo, {'thumbnail': True}, name='private_thumbnail'),
]
