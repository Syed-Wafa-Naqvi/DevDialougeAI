from django.urls import path
from chat import views

urlpatterns = [
    path('', views.home_view, name='home'),
    path('features/', views.features_view, name='features'),
    path('pricing/', views.pricing_view, name='pricing'),
    path('about/', views.about_view, name='about'),
    path('_styleguide/', views.styleguide_view, name='styleguide'),
    path('welcome/', views.welcome_view, name='welcome'),
    path('dashboard/', views.dashboard_view, name='dashboard'),
    path('new-chat/', views.new_chat_view, name='new_chat'),
    path('create-session/', views.create_session_view, name='create_session'),
    path('chat/<str:session_id>/', views.chat_view, name='chat'),
    path('chat/<str:session_id>/delete/', views.delete_session_view, name='delete_session'),
    path('chat/<str:session_id>/rename/', views.rename_session_api, name='rename_session'),
    
    # API endpoints
    path('api/chat/<str:session_id>/send/', views.send_message_api, name='send_message_api'),
    path('api/chat/<str:session_id>/stream/', views.stream_chat_api, name='stream_chat_api'),
    path('api/chat/<str:session_id>/message/<int:message_id>/delete/', views.delete_message_api, name='delete_message_api'),
    path('api/attachments/<int:attachment_id>/', views.serve_attachment_view, name='serve_attachment'),
    path('api/code/<int:code_id>/', views.get_code_file_api, name='get_code_file_api'),
    path('api/jobs/<int:job_id>/events/', views.get_job_events_api, name='get_job_events_api'),
    path('api/jobs/<int:job_id>/cancel/', views.cancel_job_api, name='cancel_job_api'),
    path('api/session/<str:session_id>/plan/', views.get_plan_api, name='get_plan_api'),
    path('api/session/<str:session_id>/plan/approve/', views.approve_plan_api, name='approve_plan_api'),
    path('api/session/<str:session_id>/cancel/', views.cancel_session_api, name='cancel_session_api'),
    path('api/session/<str:session_id>/mode/', views.update_session_mode_api, name='update_session_mode_api'),
    path('api/session/<str:session_id>/verification/', views.get_verification_api, name='get_verification_api'),
    path('api/session/<str:session_id>/verify/', views.run_verification_api, name='run_verification_api'),
    path('api/session/<str:session_id>/diffs/', views.get_session_diffs_api, name='get_session_diffs_api'),
    path('api/session/<str:session_id>/tree/', views.get_file_tree_api, name='get_file_tree_api'),
]

