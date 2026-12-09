/*
 * AVP configuration-register DMA mailbox, virtio-independent.
 * SPDX-License-Identifier: GPL-2.0-or-later
 *
 * Apple's platform expert fetches the VM host key by DMAing a request through a
 * configuration register at GPA 0x4ffff8 (layout recovered from the guest's
 * platform expert; the research notes are not part of this repository). The
 * guest builds this request in its own memory, writes its physical address to
 * the register with one 64-bit store, then polls the request for completion:
 *
 *   +0x00 u16 ver  (must be 1)
 *   +0x02 u8  dir
 *   +0x03 u8  done (guest clears it, host sets it)
 *   +0x04 u32 id   (1 = read the host key)
 *   +0x08 u64 buf  physical address of the reply buffer, below 4 GiB
 *   +0x10 u64 len  buffer length
 *
 * On done the guest reads +0x08 as the error code (0 = OK) and +0x10 as the
 * length. A request left incomplete for long enough makes the guest give up
 * with EINVAL and leave the host key NULL, which is what stops the identity
 * service from ever starting. So completion happens in the same store, while
 * the guest is still spinning.
 *
 * The mailbox is deliberately synchronous: there is no interrupt, no queue and
 * no state beyond the register.
 */

#include "qemu/osdep.h"
#include "qemu/module.h"
#include "hw/core/sysbus.h"
#include "system/memory.h"
#include "system/address-spaces.h"

#include "hw/vmapple/dma-mailbox.h"
#include "hw/vmapple/apple-identity.h"

/* Request field offsets, above. */
#define REQ_VERSION     0x00
#define REQ_DIR         0x02
#define REQ_DONE        0x03
#define REQ_ID          0x04
#define REQ_BUF         0x08
#define REQ_LEN         0x10
#define REQ_SIZE        0x20

/* Register 1 is the host key read. */
#define REG_HOST_KEY    1

/*
 * Completion codes written to +0x08. The guest only distinguishes 0 (done),
 * MAILBOX_ERR_SHORT (0xc: grow the buffer to the length at +0x10 and retry)
 * and anything else (give up).
 */
#define MAILBOX_OK              0
#define MAILBOX_ERR_VERSION     1
#define MAILBOX_ERR_ADDRESS     2
#define MAILBOX_ERR_UNKNOWN     3
#define MAILBOX_ERR_NO_KEY      5
#define MAILBOX_ERR_SHORT       0xc
#define MAILBOX_ERR_LENGTH      0x16

/* The reply buffer must sit below 4 GiB, so no larger length is meaningful. */
#define MAILBOX_LEN_MAX         0xffffffffULL

/* The host key is the 20-byte UDID; dma-mailbox.h sizes host_key[] by a literal. */
#define HOST_KEY_LEN    APPLE_IDENTITY_UDID_LEN

G_STATIC_ASSERT(sizeof(((DmaMailbox *)0)->host_key) == HOST_KEY_LEN);

/* omvm-test: begin mailbox_decide */
/*
 * The length rules for one request, kept free of QEMU state so a host-only
 * test can compile it. `key_len` is the configured host-key length, 0 when
 * nothing configured one. Returns the completion code; *copy is the number of
 * key bytes to write to `buf` and *reply_len the value for +0x10.
 *
 * - No configured key fails the request: there is no constant fallback.
 * - A length of 0 or one shorter than the key is MAILBOX_ERR_SHORT with the
 *   needed length, which is how the guest learns to grow its buffer. A
 *   truncated key is never reported as success.
 * - A length past 32 bits, or a buffer that is 0 or would end past 4 GiB, is
 *   refused.
 */
static uint32_t mailbox_decide(uint16_t ver, uint32_t id, uint64_t buf,
                               uint64_t len, uint32_t key_len,
                               uint32_t key_cap, uint32_t *copy,
                               uint64_t *reply_len)
{
    *copy = 0;
    *reply_len = 0;
    if (ver != 1) {
        return MAILBOX_ERR_VERSION;
    }
    if (id != REG_HOST_KEY) {
        return MAILBOX_ERR_UNKNOWN;
    }
    if (key_len == 0 || key_len > key_cap) {
        return MAILBOX_ERR_NO_KEY;
    }
    if (len > MAILBOX_LEN_MAX) {
        return MAILBOX_ERR_LENGTH;
    }
    if (len < key_len) {
        *reply_len = key_len;
        return MAILBOX_ERR_SHORT;
    }
    if (buf == 0 || buf >= 0x100000000ULL || 0x100000000ULL - buf < key_len) {
        return MAILBOX_ERR_ADDRESS;
    }
    *copy = key_len;
    *reply_len = key_len;
    return MAILBOX_OK;
}
/* omvm-test: end mailbox_decide */

/*
 * Opt-in trace, the same switch and file as the identity device's wire trace
 * (OMVM_IDENTITY_TRACE=PATH, opened O_NOFOLLOW and created 0600). Nothing is
 * logged otherwise, so a guest cannot grow QEMU's log by spinning on the
 * register. Key bytes are never traced.
 */
static void G_GNUC_PRINTF(1, 2) mailbox_trace(const char *fmt, ...)
{
    const char *path = getenv("OMVM_IDENTITY_TRACE");
    va_list ap;
    FILE *f;
    int fd;

    if (!path || !*path) {
        return;
    }
    fd = open(path, O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW | O_CLOEXEC,
              0600);
    if (fd < 0) {
        return;
    }
    f = fdopen(fd, "a");
    if (!f) {
        close(fd);
        return;
    }
    va_start(ap, fmt);
    vfprintf(f, fmt, ap);
    va_end(ap);
    fclose(f);
}

/* True when [addr, addr + len) is one plain RAM section: never MMIO or ROM. */
static bool mailbox_is_ram(hwaddr addr, uint64_t len)
{
    MemoryRegionSection sec;
    bool ok;

    if (!len || addr + len < addr) {
        return false;
    }
    sec = memory_region_find(get_system_memory(), addr, len);
    if (!sec.mr) {
        return false;
    }
    ok = memory_region_is_ram(sec.mr) && !memory_region_is_ram_device(sec.mr) &&
         !memory_region_is_rom(sec.mr) &&
         int128_eq(sec.size, int128_make64(len));
    memory_region_unref(sec.mr);
    return ok;
}

static uint64_t mailbox_read(void *opaque, hwaddr off, unsigned size)
{
    /* The register itself is write-only; a read returns the last address. */
    DmaMailbox *s = DMA_MAILBOX(opaque);

    return s->last_addr;
}

/* Completes one request in guest memory. */
static void mailbox_complete(DmaMailbox *s, hwaddr req)
{
    uint8_t hdr[REQ_SIZE];
    uint16_t ver;
    uint32_t id, err, copy;
    uint64_t buf, len, reply_len;

    /* The request and its reply buffer are DMA targets: guest RAM only. */
    if (!mailbox_is_ram(req, sizeof(hdr)) ||
        address_space_read(&address_space_memory, req, MEMTXATTRS_UNSPECIFIED,
                           hdr, sizeof(hdr)) != MEMTX_OK) {
        mailbox_trace("IDMAILBAD request=0x%" HWADDR_PRIx
                      " is not in guest RAM\n", req);
        return;
    }

    ver = lduw_le_p(hdr + REQ_VERSION);
    id = ldl_le_p(hdr + REQ_ID);
    buf = ldq_le_p(hdr + REQ_BUF);
    len = ldq_le_p(hdr + REQ_LEN);

    err = mailbox_decide(ver, id, buf, len, s->host_key_len,
                         sizeof(s->host_key), &copy, &reply_len);
    if (err == MAILBOX_OK &&
        (!mailbox_is_ram(buf, copy) ||
         address_space_write(&address_space_memory, buf,
                             MEMTXATTRS_UNSPECIFIED, s->host_key,
                             copy) != MEMTX_OK)) {
        err = MAILBOX_ERR_ADDRESS;
        reply_len = 0;
    }

    /* +8 carries the error code on completion, not the buffer address. */
    stq_le_p(hdr + REQ_BUF, err);
    stq_le_p(hdr + REQ_LEN, reply_len);
    hdr[REQ_DONE] = 1;

    address_space_write(&address_space_memory, req, MEMTXATTRS_UNSPECIFIED,
                        hdr, sizeof(hdr));

    mailbox_trace("IDMAILDONE id=%u len=%" PRIu64 " err=%u\n", id, reply_len,
                  err);
}

static void mailbox_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    DmaMailbox *s = DMA_MAILBOX(opaque);

    s->last_addr = val;
    if (val) {
        mailbox_complete(s, val);
    }
}

/*
 * The guest publishes the request address with one 64-bit store. A 32-bit
 * access would make each half look like a whole address, so only 8-byte
 * accesses are valid.
 */
static const MemoryRegionOps mailbox_ops = {
    .read = mailbox_read,
    .write = mailbox_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 8, .max_access_size = 8 },
    .impl = { .min_access_size = 8, .max_access_size = 8 },
};

static void mailbox_realize(DeviceState *dev, Error **errp)
{
    DmaMailbox *s = DMA_MAILBOX(dev);

    /*
     * No key until the machine sets one (create_cfg() in vmapple.c writes the
     * VM's 20 bytes after realize). Until then every request fails, rather
     * than handing all VMs the same constant.
     */
    memset(s->host_key, 0, sizeof(s->host_key));
    s->host_key_len = 0;
    memory_region_init_io(&s->iomem, OBJECT(dev), &mailbox_ops, s,
                          TYPE_DMA_MAILBOX, 0x8);
    sysbus_init_mmio(SYS_BUS_DEVICE(dev), &s->iomem);
}

static void mailbox_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);

    dc->realize = mailbox_realize;
    dc->desc = "AVP configuration DMA mailbox";
}

static const TypeInfo mailbox_info = {
    .name = TYPE_DMA_MAILBOX,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(DmaMailbox),
    .class_init = mailbox_class_init,
};

static void mailbox_register_types(void)
{
    type_register_static(&mailbox_info);
}

type_init(mailbox_register_types);
