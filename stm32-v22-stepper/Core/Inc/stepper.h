#ifndef STEPPER_H
#define STEPPER_H

#include "stm32f1xx_hal.h"

enum {
    STEPPER_AXIS_1 = 1,
    STEPPER_AXIS_2 = 2,
    STEPPER_AXES_BOTH = 3,
    STEPPER_MAX_PULSES = 25000,
    STEPPER_DEFAULT_HZ = 200,
    STEPPER_MAX_HZ = 1000,
};

HAL_StatusTypeDef Stepper_Start(uint8_t axes, uint16_t pulses, uint8_t direction_mask,
                               uint16_t speed_hz);
HAL_StatusTypeDef Stepper_Poll(void);
void Stepper_Stop(void);

#endif
