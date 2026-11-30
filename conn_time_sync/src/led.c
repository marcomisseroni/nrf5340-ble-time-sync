#include "conn_time_sync.h"
#include <zephyr/drivers/i2c.h>
#include <zephyr/drivers/gpio.h>

#define WHO_AM_I_REG 0                  // hex: 0x00
#define WHO_AM_I_EXP_CONTENT 206        // hex: 0xce
#define OPERATING_CONF_REG_ADDR 1       // hex: 0x01
#define CURRENT_BAND_REG_ADDR 3         // hex: 0x03
#define LED_RED_ADDR 16               // hex: 0x10
#define COLOR_UPDATE_REG_ADDR 64        // hex: 0x40

#define COLOR_UPDATE_REG_VAL 197        // hex: 0xc5
#define LED_RED_VAL 255               // bin: 11111111
#define OPERATING_CONF_REG_VAL 1        // bin: 00000001
#define CURRENT_BAND_REG_VAL 0          // hex: 0x00

static struct gpio_dt_spec led_en = GPIO_DT_SPEC_GET(DT_ALIAS(led0), gpios);
static const struct i2c_dt_spec i2c_dev = I2C_DT_SPEC_GET(DT_NODELABEL(rgb_led));

int led_init(void) 
{
    if(!gpio_is_ready_dt(&led_en)) {
        printk("GPIO P0.22 used for RGB led controller is not ready\n");
        return 1;
    }

    int err = gpio_pin_configure_dt(&led_en, GPIO_OUTPUT_HIGH);
    if(err) {
        printk("Error configuring the gpio for led enable as output and initializing to high: %d\n", err);
        return err;
    }

    if(!device_is_ready(i2c_dev.bus)) {
        printk("I2C bus %s is not ready\n", i2c_dev.bus->name);
        return 1;
    }

    uint8_t reg_val;
    err = i2c_reg_read_byte_dt(&i2c_dev, WHO_AM_I_REG, &reg_val);

    if(err) {
        printk("Error reading the WHO_AM_I register of the RGB led controller: %d\n", err);
        return err;
    }

    if(reg_val != WHO_AM_I_EXP_CONTENT) {
        printk("Error: the value read from the WHO_AM_I register of the RGB led controller doesn't match the expected one.\n");
        printk("Expected: 0x%02x\n", WHO_AM_I_EXP_CONTENT);
        printk("Read: 0x%02x\n", reg_val);
        return 1;
    }

    printk("RGB led controller succesfully initialized!\n");

    err = i2c_reg_write_byte_dt(&i2c_dev, OPERATING_CONF_REG_ADDR, OPERATING_CONF_REG_VAL);
    if(err) {
        printk("Error writing the register: 0x%02x. Error: %d\n", OPERATING_CONF_REG_ADDR, err);
        return err;
    }

    err = i2c_reg_write_byte_dt(&i2c_dev, CURRENT_BAND_REG_ADDR, CURRENT_BAND_REG_VAL);
    if(err) {
        printk("Error writing the register: 0x%02x. Error: %d\n", CURRENT_BAND_REG_ADDR, err);
        return err;
    }
    return 0;
}

int led_on(void)
{
    int err = i2c_reg_write_byte_dt(&i2c_dev, LED_RED_ADDR, LED_RED_VAL);
    if(err) {
        printk("Error writing the register: 0x%02x. Error: %d\n", LED_RED_ADDR, err);
        return err;
    }

    err = i2c_reg_write_byte_dt(&i2c_dev, COLOR_UPDATE_REG_ADDR, COLOR_UPDATE_REG_VAL);
    if(err) {
        printk("Error writing the register: 0x%02x. Error: %d\n", COLOR_UPDATE_REG_ADDR, err);
        return err;
    }
    return 0;
}

int led_off(void) 
{
    int err = i2c_reg_write_byte_dt(&i2c_dev, LED_RED_ADDR, 0);
    if(err) {
        printk("Error writing the register: 0x%02x. Error: %d\n", LED_RED_ADDR, err);
        return err;
    }

    err = i2c_reg_write_byte_dt(&i2c_dev, COLOR_UPDATE_REG_ADDR, COLOR_UPDATE_REG_VAL);
    if(err) {
        printk("Error writing the register: 0x%02x. Error: %d\n", COLOR_UPDATE_REG_ADDR, err);
        return err;
    }
    return 0;
}