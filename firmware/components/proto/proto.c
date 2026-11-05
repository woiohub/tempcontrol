#include "proto.h"
#include <string.h>

/* ---------------- CRC16/CCITT-FALSE ---------------- */
uint16_t proto_crc16(const uint8_t *data, size_t len)
{
    uint16_t crc = 0xFFFF;
    for (size_t i = 0; i < len; i++) {
        crc ^= (uint16_t)data[i] << 8;
        for (int b = 0; b < 8; b++) {
            crc = (crc & 0x8000) ? (uint16_t)((crc << 1) ^ 0x1021) : (uint16_t)(crc << 1);
        }
    }
    return crc;
}

static void put_le(uint8_t *p, uint32_t v, uint8_t n)
{
    for (uint8_t i = 0; i < n; i++) {
        p[i] = (uint8_t)(v >> (8 * i));
    }
}

static uint32_t get_le(const uint8_t *p, uint8_t n)
{
    uint32_t v = 0;
    for (uint8_t i = 0; i < n; i++) {
        v |= ((uint32_t)p[i]) << (8 * i);
    }
    return v;
}

/* ---------------- 写入器 ---------------- */
void tlv_w_init(tlv_w_t *w, uint8_t *buf, size_t cap)
{
    w->buf = buf;
    w->cap = cap;
    w->len = 0;
    w->ovf = false;
}

static uint8_t *tlv_reserve(tlv_w_t *w, uint8_t tag, uint8_t type, uint8_t n)
{
    if (w->ovf || w->len + 3 + n > w->cap) {
        w->ovf = true;
        return NULL;
    }
    uint8_t *p = w->buf + w->len;
    p[0] = tag;
    p[1] = type;
    p[2] = n;
    w->len += 3;
    return p + 3;
}

static void tlv_commit(tlv_w_t *w, uint8_t n)
{
    if (!w->ovf) {
        w->len += n;
    }
}

void tlv_put_u8(tlv_w_t *w, uint8_t tag, uint8_t v)
{
    uint8_t *p = tlv_reserve(w, tag, TLV_T_U8, 1);
    if (!p) return;
    p[0] = v;
    tlv_commit(w, 1);
}

void tlv_put_i16(tlv_w_t *w, uint8_t tag, int16_t v)
{
    uint8_t *p = tlv_reserve(w, tag, TLV_T_I16, 2);
    if (!p) return;
    put_le(p, (uint32_t)(uint16_t)v, 2);
    tlv_commit(w, 2);
}

void tlv_put_u16(tlv_w_t *w, uint8_t tag, uint16_t v)
{
    uint8_t *p = tlv_reserve(w, tag, TLV_T_U16, 2);
    if (!p) return;
    put_le(p, v, 2);
    tlv_commit(w, 2);
}

void tlv_put_i32(tlv_w_t *w, uint8_t tag, int32_t v)
{
    uint8_t *p = tlv_reserve(w, tag, TLV_T_I32, 4);
    if (!p) return;
    put_le(p, (uint32_t)v, 4);
    tlv_commit(w, 4);
}

void tlv_put_u32(tlv_w_t *w, uint8_t tag, uint32_t v)
{
    uint8_t *p = tlv_reserve(w, tag, TLV_T_U32, 4);
    if (!p) return;
    put_le(p, v, 4);
    tlv_commit(w, 4);
}

void tlv_put_u64(tlv_w_t *w, uint8_t tag, uint64_t v)
{
    uint8_t *p = tlv_reserve(w, tag, TLV_T_U64, 8);
    if (!p) return;
    put_le(p, (uint32_t)(v & 0xFFFFFFFFu), 4);
    put_le(p + 4, (uint32_t)(v >> 32), 4);
    tlv_commit(w, 8);
}

void tlv_put_f32(tlv_w_t *w, uint8_t tag, float v)
{
    uint8_t *p = tlv_reserve(w, tag, TLV_T_F32, 4);
    if (!p) return;
    uint32_t bits;
    memcpy(&bits, &v, 4);
    put_le(p, bits, 4);
    tlv_commit(w, 4);
}

void tlv_put_str(tlv_w_t *w, uint8_t tag, const char *s)
{
    size_t n = s ? strlen(s) : 0;
    if (n > 255) n = 255;
    uint8_t *p = tlv_reserve(w, tag, TLV_T_STR, (uint8_t)n);
    if (!p) return;
    if (n) memcpy(p, s, n);
    tlv_commit(w, (uint8_t)n);
}

void tlv_put_bytes(tlv_w_t *w, uint8_t tag, const void *p_in, uint8_t n)
{
    uint8_t *p = tlv_reserve(w, tag, TLV_T_BYTES, n);
    if (!p) return;
    if (n && p_in) memcpy(p, p_in, n);
    tlv_commit(w, n);
}

/* ---------------- 读取器 ---------------- */
void tlv_r_init(tlv_r_t *r, const uint8_t *buf, size_t len)
{
    r->buf = buf;
    r->len = len;
    r->pos = 0;
}

bool tlv_next(tlv_r_t *r, uint8_t *tag, uint8_t *type, const uint8_t **val, uint8_t *vlen)
{
    if (!r || r->pos + 3 > r->len) {
        return false;
    }
    const uint8_t *p = r->buf + r->pos;
    uint8_t n = p[2];
    if (r->pos + 3 + n > r->len) {
        return false;
    }
    *tag  = p[0];
    *type = p[1];
    *vlen = n;
    *val  = p + 3;
    r->pos += 3 + n;
    return true;
}

bool tlv_find(const uint8_t *buf, size_t len, uint8_t tag, uint8_t type,
              const uint8_t **val, uint8_t *vlen)
{
    tlv_r_t r;
    tlv_r_init(&r, buf, len);
    uint8_t t, ty, n;
    const uint8_t *v;
    while (tlv_next(&r, &t, &ty, &v, &n)) {
        if (t == tag) {
            if (type && ty != type) {
                return false;
            }
            if (val)  *val  = v;
            if (vlen) *vlen = n;
            return true;
        }
    }
    return false;
}

bool tlv_has_str(const uint8_t *buf, size_t len, uint8_t tag, char *dst, size_t dst_cap)
{
    const uint8_t *v = NULL;
    uint8_t n = 0;
    if (!tlv_find(buf, len, tag, TLV_T_STR, &v, &n)) {
        if (dst && dst_cap) dst[0] = '\0';
        return false;
    }
    if (dst && dst_cap) {
        size_t copy = (n < dst_cap - 1) ? n : dst_cap - 1;
        if (copy) memcpy(dst, v, copy);
        dst[copy] = '\0';
    }
    return true;
}

bool tlv_find_u8(const uint8_t *buf, size_t len, uint8_t tag, uint8_t *out)
{
    const uint8_t *v;
    uint8_t n;
    if (!tlv_find(buf, len, tag, TLV_T_U8, &v, &n) || n != 1) return false;
    *out = v[0];
    return true;
}

bool tlv_find_u16(const uint8_t *buf, size_t len, uint8_t tag, uint16_t *out)
{
    const uint8_t *v;
    uint8_t n;
    if (!tlv_find(buf, len, tag, TLV_T_U16, &v, &n) || n != 2) return false;
    *out = (uint16_t)get_le(v, 2);
    return true;
}

bool tlv_find_u32(const uint8_t *buf, size_t len, uint8_t tag, uint32_t *out)
{
    const uint8_t *v;
    uint8_t n;
    if (!tlv_find(buf, len, tag, TLV_T_U32, &v, &n) || n != 4) return false;
    *out = get_le(v, 4);
    return true;
}

bool tlv_find_i16(const uint8_t *buf, size_t len, uint8_t tag, int16_t *out)
{
    const uint8_t *v;
    uint8_t n;
    if (!tlv_find(buf, len, tag, TLV_T_I16, &v, &n) || n != 2) return false;
    *out = (int16_t)(uint16_t)get_le(v, 2);
    return true;
}

bool tlv_find_f32(const uint8_t *buf, size_t len, uint8_t tag, float *out)
{
    const uint8_t *v;
    uint8_t n;
    if (!tlv_find(buf, len, tag, TLV_T_F32, &v, &n) || n != 4) return false;
    uint32_t bits = get_le(v, 4);
    memcpy(out, &bits, 4);
    return true;
}

bool tlv_find_u64(const uint8_t *buf, size_t len, uint8_t tag, uint64_t *out)
{
    const uint8_t *v;
    uint8_t n;
    if (!tlv_find(buf, len, tag, TLV_T_U64, &v, &n) || n != 8) return false;
    *out = (uint64_t)get_le(v, 4) | ((uint64_t)get_le(v + 4, 4) << 32);
    return true;
}

int tlv_find_str(const uint8_t *buf, size_t len, uint8_t tag, char *dst, size_t dst_cap)
{
    const uint8_t *v;
    uint8_t n;
    if (dst_cap == 0) return 0;
    if (!tlv_find(buf, len, tag, TLV_T_STR, &v, &n)) {
        dst[0] = '\0';
        return 0;
    }
    size_t copy = (n < dst_cap - 1) ? n : dst_cap - 1;
    memcpy(dst, v, copy);
    dst[copy] = '\0';
    return (int)copy;
}

/* ---------------- 报文 ---------------- */
size_t proto_write_header(uint8_t *out, uint8_t type, uint32_t seq, uint16_t payload_len)
{
    out[0] = (uint8_t)(PROTO_MAGIC & 0xFF);
    out[1] = (uint8_t)(PROTO_MAGIC >> 8);
    out[2] = PROTO_VERSION;
    out[3] = type;
    put_le(out + 4, seq, 4);
    put_le(out + 8, payload_len, 2);
    uint16_t crc = proto_crc16(out, 10);
    put_le(out + 10, crc, 2);
    return PROTO_HDR_LEN;
}

size_t proto_build(uint8_t *out, size_t cap, uint8_t type, uint32_t seq, const tlv_w_t *payload)
{
    size_t plen = payload ? payload->len : 0;
    if (plen > PROTO_MAX_PAYLOAD || cap < PROTO_HDR_LEN + plen) {
        return 0;
    }
    proto_write_header(out, type, seq, (uint16_t)plen);
    if (plen) {
        memcpy(out + PROTO_HDR_LEN, payload->buf, plen);
    }
    return PROTO_HDR_LEN + plen;
}

esp_err_t proto_decode_header(const uint8_t hdr[PROTO_HDR_LEN], uint8_t *type,
                              uint32_t *seq, uint16_t *payload_len)
{
    if (hdr[0] != (PROTO_MAGIC & 0xFF) || hdr[1] != (PROTO_MAGIC >> 8)) {
        return ESP_ERR_INVALID_STATE;
    }
    if (hdr[2] != PROTO_VERSION) {
        return ESP_ERR_NOT_SUPPORTED;
    }
    uint16_t crc = (uint16_t)get_le(hdr + 10, 2);
    if (proto_crc16(hdr, 10) != crc) {
        return ESP_ERR_INVALID_CRC;
    }
    uint16_t plen = (uint16_t)get_le(hdr + 8, 2);
    if (plen > PROTO_MAX_PAYLOAD) {
        return ESP_ERR_INVALID_SIZE;
    }
    *type        = hdr[3];
    *seq         = get_le(hdr + 4, 4);
    *payload_len = plen;
    return ESP_OK;
}
