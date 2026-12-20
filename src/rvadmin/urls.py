from django.urls import path


from .views import *
from .facebook_views import facebook_connect, facebook_import, facebook_media

urlpatterns = [
    # Examples:
    
    path('instagram_connect/<str:iid>/', instagram_connect, name='instagram_connect'),
    path('instagram_oauth_start/', instagram_oauth_start, name='instagram_oauth_start'),
    path('instagram_oauth_return/', instagram_oauth_return, name='instagram_oauth_return'),

    path('flickr_connect/<str:iid>/', flickr_connect, name='flickr_connect'),
    path('flickr_return/',flickr_return, name='flickr_return'),

    path('twitter_connect/<int:iid>/', twitter_connect, name='twitter_connect'),
    path('facebook_connect/<int:iid>/', facebook_connect, name='facebook_connect'),
    path('facebook_connect/<int:iid>/import/', facebook_import, name='facebook_import'),
    path('facebook_connect/<int:iid>/media/', facebook_media, name='facebook_media'),

    path('', admin_index, name='admin_index'),
    path('moderate/', moderate, name='moderate'),
    
    path('fix_item/<int:iid>/', fix_item, name='fix_item'),
    path('contextualize_item/<int:iid>/', contextualize_item, name='contextualize_item'),
    path('item_status/<int:iid>/', set_item_status, name='set_item_status'),


]
