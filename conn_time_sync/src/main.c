/*
 * Copyright (c) 2024 Nordic Semiconductor ASA
 *
 * SPDX-License-Identifier: LicenseRef-Nordic-5-Clause
 */

#include <zephyr/kernel.h>
#include <zephyr/bluetooth/bluetooth.h>
#include <zephyr/bluetooth/addr.h>
#include <SEGGER_RTT.h>
#include "conn_time_sync.h"

static bt_addr_le_t addrs;
static size_t count = 1;
static char addrs_str[BT_ADDR_LE_STR_LEN];

int main(void)
{
	int err = gap9_power_on();
	if(err) {
		printk("Error powering on GAP9: %d\n", err);
	}
	err = bt_enable(NULL);
	if (err) {
		printk("Bluetooth init failed (err %d)\n", err);
		return 1;
	}

	bt_id_get(&addrs, &count);
	bt_addr_le_to_str(&addrs, addrs_str, sizeof(addrs_str));
	printk("Address of the board: %s\n", addrs_str);

	char role;
	err = imu_init();
	if(err) {
		printk("Error initializing the IMU: %d\n", err);
		return 1;
	}

	err = led_init();
	if(err) {
		printk("Error initializing the RGB led controller: %d\n", err);
		return 1;
	}
	
	printk("Starting connection time sync sample.\n");
	printk("Choose device role - type c (central) or p (peripheral): ");

	do {

		role = SEGGER_RTT_GetKey();

		switch (role) {
		case 'p':
			printk("\nPeripheral. Starting advertising\n");
			peripheral_start();
			break;
		case 'c':
			printk("\nCentral. Starting scanning\n");
			central_start();
			break;
		default:
			k_msleep(100);
			break;
		}
	} while (role != 'c' && role != 'p');
}
