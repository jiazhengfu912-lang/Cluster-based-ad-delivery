#ifndef STEPPER_H
#define STEPPER_H

#include "stm32f1xx_hal.h"

void Stepper_HoldStepLow(void);
HAL_StatusTypeDef Stepper_Move(uint32_t pulse_count, GPIO_PinState direction);

#endif
