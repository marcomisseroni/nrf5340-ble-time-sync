#include "conn_time_sync.h"
#include <zephyr/drivers/gpio.h>

#define USER_NODE DT_PATH(zephyr_user)

#if DT_NODE_HAS_PROP(USER_NODE, gap9_pwr_gpios)
static const struct gpio_dt_spec gap9_pwr = GPIO_DT_SPEC_GET(USER_NODE, gap9_pwr_gpios);
static const struct gpio_dt_spec gap9_sel = GPIO_DT_SPEC_GET(USER_NODE, gap9_spi_sel_gpios);

int gap9_power_on(void)
{
	if (!gpio_is_ready_dt(&gap9_pwr) || !gpio_is_ready_dt(&gap9_sel)) {
		return -ENODEV;
	}
	int err = gpio_pin_configure_dt(&gap9_sel, GPIO_OUTPUT_ACTIVE);
	if (err) {
		return err;
	}
	return gpio_pin_configure_dt(&gap9_pwr, GPIO_OUTPUT_ACTIVE);
}
#else
/* Board senza GAP9 (es. DK): non fa niente */
int gap9_power_on(void) { return 0; }
#endif
