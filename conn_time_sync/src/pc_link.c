#include "conn_time_sync.h"
#include <zephyr/bluetooth/bluetooth.h>
#include <zephyr/bluetooth/conn.h>
#include <zephyr/bluetooth/gatt.h>
#include <zephyr/sys/byteorder.h>

#define DEVICE_NAME_PC_CONN "sensei_node"
#define HEADER_LEN 9		// rec_axes (uint8) + saved_samples (uint32) + saved_ts (uint32)
#define ATT_NOTIFY_HDR_LEN 3	// ATT opcode (1 B) + attribute handle (2 B) in every notification
#define SEND_THREAD_STACK_SIZE 1024
#define SEND_THREAD_PRIORITY 7	// lower priority than the IMU work queue (5)

/* Recording buffers, defined in imu.c */
extern uint32_t saved_samples;
extern volatile int16_t rec_buf[];
extern volatile uint64_t rec_ts[];
extern volatile uint32_t saved_ts;
extern volatile const uint8_t rec_axes;

/* Given by pc_link_send_data() at the end of a recording, taken by the send thread */
static K_SEM_DEFINE(send_sem, 0, 1);

static const struct bt_data ad[] = {
	BT_DATA_BYTES(BT_DATA_FLAGS, (BT_LE_AD_GENERAL | BT_LE_AD_NO_BREDR)),
	BT_DATA(BT_DATA_NAME_COMPLETE, DEVICE_NAME_PC_CONN, sizeof(DEVICE_NAME_PC_CONN) - 1),
};

static struct bt_conn *pc_conn = NULL;
static bool notify_enabled = false;

static void data_ccc_changed(const struct bt_gatt_attr *attr, uint16_t value)
{
    notify_enabled = (value == BT_GATT_CCC_NOTIFY);
    printk("PC notifications: %d\n", notify_enabled);
}

BT_GATT_SERVICE_DEFINE(pc_data_service,
    BT_GATT_PRIMARY_SERVICE(BT_UUID_DATA_SERVICE),
    BT_GATT_CHARACTERISTIC(BT_UUID_DATA_CHAR,
        BT_GATT_CHRC_NOTIFY,
        BT_GATT_PERM_NONE, NULL, NULL, NULL),
    BT_GATT_CCC(data_ccc_changed, BT_GATT_PERM_READ | BT_GATT_PERM_WRITE));

void pc_adv_start(void) 
{
    int err;
    err = bt_le_adv_start(BT_LE_ADV_CONN_FAST_2, ad, ARRAY_SIZE(ad), NULL, 0);
    if (err) {
		printk("Advertising failed to start (err %d)\n", err);
		return;
	}

	printk("PC advertising started\n");
}

void pc_link_set_conn(struct bt_conn *conn)
{
    pc_conn = bt_conn_ref(conn);
}

void pc_link_clear_conn(void)
{
    if(pc_conn != NULL) {
        bt_conn_unref(pc_conn);
        pc_conn = NULL;
    }
}

struct bt_conn* pc_link_get_conn(void) 
{
    return pc_conn;
}

void pc_link_send_data(void)
{
    k_sem_give(&send_sem);
}

/* Send len bytes from data as notifications of at most chunk_len bytes each.
 * Called from the send thread: when the BLE buffers are full, bt_gatt_notify() waits
 * for a free buffer, so no chunk is skipped.
 * Returns 0 on success, the bt_gatt_notify() error otherwise (e.g. -ENOTCONN).
 */
static int send_part(struct bt_conn *conn, const uint8_t *data, size_t len, uint16_t chunk_len)
{
    size_t sent = 0;

    while (sent < len) {
        uint16_t n = MIN(chunk_len, len - sent);
        int err = bt_gatt_notify(conn, &pc_data_service.attrs[1], data + sent, n);

        if (err) {
            return err;
        }
        sent += n;
    }

    return 0;
}

/* Send header + rec_buf + rec_ts to the PC as one byte stream (little endian). */
static void send_recording(void)
{
    if (pc_conn == NULL || !notify_enabled) {
        printk("PC not connected or not subscribed, data stays in RAM\n");
        return;
    }

    /* Own reference: if the PC disconnects during the transfer, disconnected() releases
     * pc_conn, but this pointer stays valid until the unref below.
     */
    struct bt_conn *conn = bt_conn_ref(pc_conn);
    uint16_t chunk_len = bt_gatt_get_mtu(conn) - ATT_NOTIFY_HDR_LEN;

    uint8_t header[HEADER_LEN];
    header[0] = rec_axes;
    sys_put_le32(saved_samples, &header[1]);
    sys_put_le32(saved_ts, &header[5]);

    /* rec_buf and rec_ts are sent straight from RAM: the nRF5340 is little endian,
     * the same byte order the PC script reads ('<i2' and '<u8').
     */
    size_t samples_len = (size_t)saved_samples * rec_axes * sizeof(int16_t);
    size_t ts_len = (size_t)saved_ts * sizeof(uint64_t);

    printk("Sending %zu bytes to the PC (chunk %u B)\n", HEADER_LEN + samples_len + ts_len, chunk_len);

    int err = send_part(conn, header, HEADER_LEN, chunk_len);
    if (!err) {
        err = send_part(conn, (const uint8_t *)rec_buf, samples_len, chunk_len);
    }
    if (!err) {
        err = send_part(conn, (const uint8_t *)rec_ts, ts_len, chunk_len);
    }

    if (err) {
        printk("Data transfer aborted (err %d), data stays in RAM\n", err);
    } else {
        printk("Data sent: %zu bytes\n", HEADER_LEN + samples_len + ts_len);
    }

    bt_conn_unref(conn);
}

static void send_thread(void *p1, void *p2, void *p3)
{
    ARG_UNUSED(p1);
    ARG_UNUSED(p2);
    ARG_UNUSED(p3);

    while (1) {
        k_sem_take(&send_sem, K_FOREVER);
        send_recording();
    }
}

K_THREAD_DEFINE(send_thread_id, SEND_THREAD_STACK_SIZE, send_thread, NULL, NULL, NULL,
                SEND_THREAD_PRIORITY, 0, 0);
