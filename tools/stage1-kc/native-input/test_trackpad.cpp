#include <assert.h>
#include <stdio.h>
#include <string.h>
#include <vector>

#define X1E_TRACKPAD_TEST 1
#include "X1ETrackpad.h"
#include "hid-mt2.h"

static void testSchedule()
{
    X1ETrackpadSchedule schedule;
    assert(!schedule.observe(0, false, false, false, false));
    assert(schedule.nextCheckUs == 250000);
    assert(schedule.observe(250000, true, false, false, false));
    assert(!schedule.observe(500000, true, false, false, false));
    assert(!schedule.observe(750000, true, true, true, false));
    assert(schedule.nextCheckUs == 1750000);
    assert(!schedule.observe(1750000, true, true, false, true));
    assert(schedule.nextCheckUs == 2000000);
    assert(!schedule.observe(2000000, true, false, false, true));
    assert(schedule.kicks == 1);
    for (uint32_t step = 0; step < 9; ++step)
        assert(schedule.observe(2250000 + 1000000 * step, true, false, false, false));
    assert(!schedule.observe(12000000, true, false, false, false));
    assert(!schedule.observe(5000000000ull, true, true, true, false));
    assert(schedule.nextCheckUs == 5001000000ull);
}

static struct hid_ptp_layout makeLayout()
{
    struct hid_ptp_layout layout = {};
    layout.report_id = 1;
    layout.report_bytes = 20;
    layout.width_um = 133000;
    layout.height_um = 78000;
    layout.x_max = 13300;
    layout.y_max = 7800;
    layout.fingers = 3;
    layout.has_confidence = 1;
    layout.buttons = 1;
    for (uint16_t slot = 0; slot < layout.fingers; ++slot) {
        const uint16_t start = 40 * slot;
        auto &fields = layout.finger[slot];
        fields.tip = {start, 1, 0, 0, 1};
        fields.confidence = {uint16_t(start + 1), 1, 0, 0, 1};
        fields.id = {uint16_t(start + 2), 6, 0, 0, 63};
        fields.x = {uint16_t(start + 8), 16, 0, 0, layout.x_max};
        fields.y = {uint16_t(start + 24), 16, 0, 0, layout.y_max};
    }
    layout.contact_count = {120, 8, 0, 0, 5};
    layout.scan_time = {128, 16, 0, 0, 65535};
    layout.button[0] = {144, 1, 0, 0, 1};
    return layout;
}

struct TestTrackpad {
    struct hid_mt2 sensor = {};
    uint8_t report[HID_MT2_MAX_REPORT] = {};
    uint64_t nowUs = 1000000u;
    uint32_t frames = 0;
    int32_t lastY = 7800;

    void checkStage(uint32_t expected) const
    {
        assert(report[0] == HID_MT2_REPORT_ID);
        assert(report[8] == HID_MT2_FRAME_ID);
        assert(!(report[9] & HID_MT2_FLAG_BUTTON));
        for (unsigned finger = 0; finger < 4; ++finger) {
            const auto *contact = report + 12 + HID_MT2_CONTACT_BYTES * finger;
            assert(contact[3] >> 5 == expected);
            assert((contact[8] & 15u) == finger + 1);
        }
    }

    static void decoded(void *context, const struct hid_ptp_contact *contacts, uint32_t count,
                        uint32_t buttons, uint32_t scan, int hasScan)
    {
        auto &pad = *static_cast<TestTrackpad *>(context);
        assert(count == 4 && !buttons && hasScan);
        for (uint32_t finger = 0; finger < count; ++finger) {
            assert(contacts[finger].id == finger);
            assert(contacts[finger].tip == (pad.frames < X1ETrackpadSwipe::kLift));
            assert(contacts[finger].confident && contacts[finger].y <= pad.lastY);
        }
        pad.lastY = contacts[0].y;
        assert(hid_mt2_frame(&pad.sensor, contacts, count, buttons, scan, hasScan, pad.nowUs,
                             pad.report, sizeof(pad.report)) == 48);
        pad.checkStage(!pad.frames ? HID_MT2_STAGE_MAKE :
                       pad.frames == X1ETrackpadSwipe::kLift ? HID_MT2_STAGE_BREAK : HID_MT2_STAGE_TOUCH);
        ++pad.frames;
    }
};

static void testFourFingerSwipe(bool interrupt)
{
    TestTrackpad pad;
    struct hid_ptp_engine engine = {};
    struct hid_ptp_sink sink = {
        &pad,
        [](void *, int32_t, int32_t, uint32_t) { assert(false); },
        [](void *, int32_t, int32_t, uint32_t) { assert(false); },
        TestTrackpad::decoded
    };
    auto layout = makeLayout();
    assert(X1ETrackpadSwipe::compatible(layout));
    hid_ptp_engine_init(&engine, &layout);
    assert(hid_mt2_init(&pad.sensor, &layout) == HID_MT2_OK);
    X1ETrackpadSwipe swipe;
    swipe.startedUs = pad.nowUs;
    while (swipe.index <= X1ETrackpadSwipe::kLift) {
        assert(pad.nowUs >= swipe.nextFrameUs);
        swipe.issue(layout, pad.nowUs, [&](const uint8_t *packet, uint32_t length) {
            assert(hid_ptp_engine_report(&engine, packet, length, pad.nowUs, 0, &sink) == HID_PTP_FRAME);
        });
        assert(!engine.pending_want && pad.frames == swipe.index);
        if (interrupt && swipe.index == 10) {
            hid_mt2_reset(&pad.sensor);
            hid_ptp_engine_reset(&engine, pad.nowUs, &sink);
            pad.nowUs += 8000;
            assert(hid_mt2_tick(&pad.sensor, pad.nowUs, pad.report, sizeof(pad.report)) == 48);
            pad.checkStage(HID_MT2_STAGE_BREAK);
            break;
        }
        pad.nowUs += 8000;
    }
    if (!interrupt) {
        assert(pad.lastY == 1950);
        assert(engine.stats.reports == 68 && engine.stats.frames == 34);
        assert(engine.stats.hybrid_partial == 34 && !engine.stats.hybrid_dropped);
        assert(engine.stats.max_fingers == 4 && !engine.stats.bad_length);
        assert(!pad.sensor.stats.dropped && !pad.sensor.stats.jumps);
        assert(!pad.sensor.stats.duplicate_ids && !pad.sensor.stats.vanished && pad.sensor.stats.lifts == 4);
    } else {
        pad.nowUs += 8000;
    }
    assert(hid_mt2_tick(&pad.sensor, pad.nowUs, pad.report, sizeof(pad.report)) == 48);
    pad.checkStage(HID_MT2_STAGE_OUT);
    assert(hid_mt2_tick(&pad.sensor, pad.nowUs + 8000, pad.report, sizeof(pad.report)) == 12);
    assert(!hid_mt2_busy(&pad.sensor));
    layout.fingers = 2;
    assert(!X1ETrackpadSwipe::compatible(layout));
}

static void appendFingerCollection(std::vector<uint8_t> &d)
{
    const uint8_t finger[] = {
        0x05, 0x0d,                   // Usage Page (Digitizers)
        0x09, 0x22,                   // Usage (Finger)
        0xa1, 0x02,                   // Collection (Logical)
        0x09, 0x47,                   //   Usage (Confidence)
        0x09, 0x42,                   //   Usage (Tip Switch)
        0x15, 0x00,                   //   Logical Minimum (0)
        0x25, 0x01,                   //   Logical Maximum (1)
        0x75, 0x01,                   //   Report Size (1)
        0x95, 0x02,                   //   Report Count (2)
        0x81, 0x02,                   //   Input (Data,Var,Abs)
        0x95, 0x02,                   //   Report Count (2)
        0x81, 0x03,                   //   Input (Const,Var,Abs)
        0x75, 0x04,                   //   Report Size (4)
        0x09, 0x51,                   //   Usage (Contact Identifier)
        0x25, 0x0f,                   //   Logical Maximum (15)
        0x95, 0x01,                   //   Report Count (1)
        0x81, 0x02,                   //   Input (Data,Var,Abs)
        0x05, 0x01,                   //   Usage Page (Generic Desktop)
        0x15, 0x00,                   //   Logical Minimum (0)
        0x26, 0xa8, 0x0e,             //   Logical Maximum (3752)
        0x75, 0x10,                   //   Report Size (16)
        0x55, 0x0e,                   //   Unit Exponent (-2)
        0x65, 0x11,                   //   Unit (SI Linear: cm)
        0x09, 0x30,                   //   Usage (X)
        0x35, 0x00,                   //   Physical Minimum (0)
        0x46, 0x28, 0x05,             //   Physical Maximum (1320 -> 132 mm)
        0x95, 0x01,                   //   Report Count (1)
        0x81, 0x02,                   //   Input (Data,Var,Abs)
        0x46, 0x02, 0x03,             //   Physical Maximum (770 -> 77 mm)
        0x26, 0x86, 0x08,             //   Logical Maximum (2182)
        0x09, 0x31,                   //   Usage (Y)
        0x81, 0x02,                   //   Input (Data,Var,Abs)
        0xc0,                         // End Collection
    };
    d.insert(d.end(), finger, finger + sizeof(finger));
}

static std::vector<uint8_t> makeVendorHeavyTouchpadRdesc(uint16_t vendorFeatureBytes)
{
    std::vector<uint8_t> d;
    const uint8_t prefix[] = {
        // Mouse collection with trailing 4-byte vendor feature containing 0xff00:0xc5 at index 1.
        0x05, 0x01, 0x09, 0x02, 0xa1, 0x01,
        0x06, 0x00, 0xff, 0x85, 0x0e, 0x09, 0x01, 0x09, 0xc5,
        0x15, 0x00, 0x26, 0xff, 0x00, 0x75, 0x08, 0x95, 0x04, 0xb1, 0x02,
        0xc0,
        // Vendor collection with 4-byte 0xff00:0xc5 (index 0, outside Touch Pad) + large diagnostic feature.
        0x06, 0x00, 0xff, 0x09, 0x01, 0xa1, 0x01,
        0x85, 0x0d, 0x09, 0xc5, 0x15, 0x00, 0x26, 0xff, 0x00, 0x75, 0x08, 0x95, 0x04, 0xb1, 0x02,
        0x85, 0x0c, 0x09, 0xc6, 0x75, 0x08,
        0x96, uint8_t(vendorFeatureBytes & 0xffu), uint8_t(vendorFeatureBytes >> 8),
        0xb1, 0x02,
        0xc0,
        // Touch Pad (0x0d:0x05) application collection.
        0x05, 0x0d, 0x09, 0x05, 0xa1, 0x01,
        0x85, 0x54,
        0x05, 0x09, 0x09, 0x01, 0x15, 0x00, 0x25, 0x01, 0x75, 0x01, 0x95, 0x01, 0x81, 0x02,
        0x95, 0x03, 0x81, 0x03,
        0x05, 0x0d, 0x09, 0x54, 0x25, 0x0f, 0x75, 0x04, 0x95, 0x01, 0x81, 0x02,
        0x09, 0x56, 0x26, 0xff, 0xff, 0x75, 0x10, 0x95, 0x01, 0x81, 0x02,
    };
    d.insert(d.end(), prefix, prefix + sizeof(prefix));
    for (int i = 0; i < 5; ++i)
        appendFingerCollection(d);
    const uint8_t suffix[] = {
        // Capabilities (id=0x02) + 256-byte THQA blob (id=0x06) inside Touch Pad.
        0x05, 0x0d, 0x85, 0x02, 0x09, 0x55, 0x09, 0x59, 0x15, 0x00, 0x25, 0x0f,
        0x75, 0x04, 0x95, 0x02, 0xb1, 0x02,
        0x06, 0x00, 0xff, 0x85, 0x06, 0x09, 0xc5, 0x15, 0x00, 0x26, 0xff, 0x00,
        0x75, 0x08, 0x96, 0x00, 0x01, 0xb1, 0x02,
        0xc0,
        // Device Configuration (0x0d:0x0e): 16-bit Input Mode (id=0x03) + Selective Reporting (id=0x05).
        0x05, 0x0d, 0x09, 0x0e, 0xa1, 0x01,
        0x85, 0x03, 0x09, 0x22, 0xa1, 0x00,
        0x09, 0x52, 0x15, 0x00, 0x25, 0x0a, 0x75, 0x10, 0x95, 0x01, 0xb1, 0x02,
        0xc0,
        0x09, 0x22, 0xa1, 0x00,
        0x85, 0x05, 0x09, 0x57, 0x09, 0x58, 0x75, 0x01, 0x95, 0x02, 0x25, 0x01, 0xb1, 0x02,
        0x95, 0x0e, 0xb1, 0x03,
        0xc0,
        0xc0,
    };
    d.insert(d.end(), suffix, suffix + sizeof(suffix));
    return d;
}

static void testVendorFeaturesAndBlobScope()
{
    // ELAN 04f3:3303 ships a 1280-byte vendor diagnostic feature (id=0x0c) and a 4-byte 0xff00:0xc5
    // vendor feature (id=0x0d) ahead of the Touch Pad collection's 256-byte THQA blob (id=0x06).
    const auto rdesc = makeVendorHeavyTouchpadRdesc(1280);
    struct hid_ptp_layout layout = {};
    assert(hid_ptp_layout(rdesc.data(), uint32_t(rdesc.size()), &layout) == HID_PTP_OK);
    assert(layout.report_id == 0x54 && layout.fingers == 5 && layout.has_confidence == 1);
    assert(layout.width_um == 132000 && layout.height_um == 77000);
    assert(layout.blob.report_id == 0x06 && layout.blob.report_bytes == 257);
    assert(layout.contact_max.report_id == 0x02 && layout.pad_type.report_id == 0x02);
    assert(layout.input_mode.report_id == 0x03 && layout.input_mode.report_bytes == 3);
    assert(layout.surface_switch.report_id == 0x05 && layout.button_switch.report_id == 0x05);

    struct hid_mt2 sensor = {};
    assert(hid_mt2_init(&sensor, &layout) == HID_MT2_OK);

    struct MockDevice {
        uint8_t mode[3] = {0x03, 0x00, 0x00};
        uint8_t selective[3] = {};
    } dev;
    const struct hid_ptp_io io = {
        &dev,
        [](void *ctx, uint8_t id, uint8_t *buf, uint32_t cap, uint32_t *got) -> int {
            auto &m = *static_cast<MockDevice *>(ctx);
            if (id == 0x06 && cap >= 257) {
                memset(buf, 0xa5, 257);
                buf[0] = 0x06;
                *got = 257;
                return 0;
            }
            if (id == 0x02 && cap >= 2) {
                buf[0] = 0x02;
                buf[1] = 0x05;
                *got = 2;
                return 0;
            }
            if (id == 0x03 && cap >= 3) {
                memcpy(buf, m.mode, 3);
                *got = 3;
                return 0;
            }
            return -1;
        },
        [](void *ctx, const uint8_t *report, uint32_t len) -> int {
            auto &m = *static_cast<MockDevice *>(ctx);
            if (len == 3 && report[0] == 0x03) {
                memcpy(m.mode, report, 3);
                return 0;
            }
            if (len == 3 && report[0] == 0x05) {
                memcpy(m.selective, report, 3);
                return 0;
            }
            return -1;
        }
    };
    uint8_t scratch[264] = {};
    struct hid_ptp_setup setup = {};
    assert(hid_ptp_enable(&layout, &io, scratch, sizeof(scratch), &setup) == HID_PTP_ENABLED);
    assert(setup.blob_read == 1 && setup.blob_bytes == 257);
    assert(setup.caps_read == 1 && setup.max_contacts == 5 && setup.pad_type == 0);
    assert(setup.mode_after == HID_PTP_MODE_TOUCHPAD && dev.mode[1] == 3 && dev.mode[2] == 0);
    assert(setup.selective_written == 1 && dev.selective[1] == 0x03);

    // Feature reports exceeding MAX_FEATURE_BITS (4096 B) are still rejected.
    const auto oversize = makeVendorHeavyTouchpadRdesc(4097);
    assert(hid_ptp_layout(oversize.data(), uint32_t(oversize.size()), &layout) == HID_PTP_MALFORMED);
}

int main()
{
    testSchedule();
    testFourFingerSwipe(false);
    testFourFingerSwipe(true);
    testVendorFeaturesAndBlobScope();
    puts("trackpad PASS: idle handover, bounded kicks, four-finger PTP merge, MT stages, interrupted release, ELAN PTP layout");
}
