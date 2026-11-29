#ifndef UART_BENCH_H
#define UART_BENCH_H

#include "stm32f1xx_hal.h"

HAL_StatusTypeDef UartBench_Init(void);
void UartBench_Poll(void);

#endif
