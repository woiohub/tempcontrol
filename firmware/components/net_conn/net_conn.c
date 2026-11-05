#include "net_conn.h"

#include <string.h>
#include <errno.h>
#include "lwip/sockets.h"
#include "lwip/inet.h"
#include "esp_log.h"

static const char *TAG = "net_conn";

int net_conn_connect(const char *ip, uint16_t port, uint32_t timeout_ms)
{
    if (!ip || !ip[0]) {
        return -1;
    }

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port   = htons(port);
    if (inet_pton(AF_INET, ip, &addr.sin_addr) != 1) {
        ESP_LOGW(TAG, "IP 格式非法：%s", ip);
        return -1;
    }

    int fd = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (fd < 0) {
        return -1;
    }

    int on = 1;
    ioctl(fd, FIONBIO, &on);

    int rc = connect(fd, (struct sockaddr *)&addr, sizeof(addr));
    if (rc != 0 && errno != EINPROGRESS) {
        close(fd);
        return -1;
    }

    if (rc != 0) {
        fd_set wfds;
        FD_ZERO(&wfds);
        FD_SET(fd, &wfds);
        struct timeval tv = {
            .tv_sec  = timeout_ms / 1000,
            .tv_usec = (timeout_ms % 1000) * 1000,
        };
        if (select(fd + 1, NULL, &wfds, NULL, &tv) <= 0) {
            close(fd);
            return -1;
        }
        int so_err = 0;
        socklen_t el = sizeof(so_err);
        if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &so_err, &el) != 0 || so_err != 0) {
            close(fd);
            return -1;
        }
    }

    on = 0;
    ioctl(fd, FIONBIO, &on);          /* 恢复阻塞：上层依赖 SO_RCVTIMEO / SO_SNDTIMEO */
    return fd;
}
