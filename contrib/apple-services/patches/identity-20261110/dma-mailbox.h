/*
 * AVP configuration-register DMA mailbox.
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#ifndef HW_VMAPPLE_DMA_MAILBOX_H
#define HW_VMAPPLE_DMA_MAILBOX_H

#include "hw/core/sysbus.h"

#define TYPE_DMA_MAILBOX "vmapple.dma-mailbox"
OBJECT_DECLARE_SIMPLE_TYPE(DmaMailbox, DMA_MAILBOX)

struct DmaMailbox {
    SysBusDevice parent_obj;

    MemoryRegion iomem;
    uint64_t last_addr;
    /*
     * The host key is the 20 raw UDID bytes, not an opaque 32-byte blob:
     * IdentityService asserts _hostKey->getLength() and the kext then hex
     * expands exactly those bytes, so the length and content both matter.
     * 20 == APPLE_IDENTITY_UDID_LEN; dma-mailbox.c and vmapple.c assert it
     * (this header stays independent of the identity device's header).
     */
    uint8_t host_key[20];
    /*
     * Bytes of host_key[] in use. 0 (the realize default) means no key was
     * configured and every request fails; a value above sizeof(host_key) is
     * treated the same way, never as a longer copy.
     */
    uint32_t host_key_len;
};

#endif