#include "stepper.h"
#include "main.h"
#include "tim.h"

enum {
    DIR_SETUP_MS = 2,
    STEP_TIMEOUT_MS = 20,
};

void Stepper_HoldStepLow(void)
{
    GPIO_InitTypeDef pin = {
        .Pin = GPIO_PIN_0,
        .Mode = GPIO_MODE_OUTPUT_PP,
        .Pull = GPIO_NOPULL,
        .Speed = GPIO_SPEED_FREQ_LOW,
    };
    HAL_GPIO_WritePin(GPIOA, pin.Pin, GPIO_PIN_RESET);
    HAL_GPIO_Init(GPIOA, &pin);
}

HAL_StatusTypeDef Stepper_Move(uint32_t pulse_count, GPIO_PinState direction)
{
    if (pulse_count == 0) {
        return HAL_OK;
    }

    HAL_GPIO_WritePin(STEPPER_DIR_GPIO_Port, STEPPER_DIR_Pin, direction);
    HAL_Delay(DIR_SETUP_MS);

    // PWM2 begins low and ends low at rollover. OPM stops the timer at
    // rollover, so each software start emits one full pulse.
    SET_BIT(htim2.Instance->CR1, TIM_CR1_OPM);
    __HAL_TIM_SET_COUNTER(&htim2, 0);

    // Transfer the compare value before exposing the timer output on PA0.
    HAL_StatusTypeDef status = HAL_TIM_GenerateEvent(&htim2, TIM_EVENTSOURCE_UPDATE);
    if (status != HAL_OK) {
        return status;
    }
    HAL_TIM_MspPostInit(&htim2);
    status = HAL_TIM_PWM_Start(&htim2, TIM_CHANNEL_1);
    if (status != HAL_OK) {
        Stepper_HoldStepLow();
        return status;
    }

    for (uint32_t sent = 0; sent < pulse_count; ++sent) {
        if (sent != 0) {
            __HAL_TIM_ENABLE(&htim2);
        }
        const uint32_t started_at = HAL_GetTick();
        while (READ_BIT(htim2.Instance->CR1, TIM_CR1_CEN) != 0) {
            if ((HAL_GetTick() - started_at) >= STEP_TIMEOUT_MS) {
                Stepper_HoldStepLow();
                HAL_TIM_PWM_Stop(&htim2, TIM_CHANNEL_1);
                return HAL_TIMEOUT;
            }
        }
    }

    Stepper_HoldStepLow();
    return HAL_TIM_PWM_Stop(&htim2, TIM_CHANNEL_1);
}
