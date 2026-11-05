idf_component_register(
    SRCS "wifi_mgr.c"
    INCLUDE_DIRS "include"
    REQUIRES app_state esp_wifi esp_event esp_netif lwip
)
