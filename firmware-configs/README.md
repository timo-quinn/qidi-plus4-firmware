# Plus4 mainline firmware configurations

The [Plus4 Unofficial builder](../docs/firmware/UNOFFICIAL-PLUS4.md) uses
four Kconfig fragments to build matching applications and bootloaders from
source. The board settings come from two reference Plus4 printers examined
on 2026-07-13, one with a Box on firmware 1.8.2 and one without on 1.7.3.

| Image | MCU | Image address | Transport |
| --- | --- | --- | --- |
| Mainboard Katapult (experimental) | STM32F401XC, 8 MHz crystal | `0x08000000` | USART1, 500000 baud |
| Mainboard Klipper | STM32F401XC, 8 MHz crystal | `0x08008000` | USART1, 500000 baud |
| Toolhead Katapult | STM32F103XE, 8 MHz crystal | `0x08000000` | USART1 PB7/PB6, 500000 baud |
| Toolhead Klipper | STM32F103XE, 8 MHz crystal | `0x08002000` | USART1 PB7/PB6, 500000 baud |

The independent layout reserves 32 KiB for mainboard Katapult and 8 KiB
for toolhead Katapult. The mainboard bootloader remains unverified on
hardware. Do not flash the independent alpha.

The separate [migration CLI](../tools/migration/qidi_plus4.py) builds
three images. Its mainboard Klipper application starts at the same
address and uses QIDI's resident 32 KiB bootloader. Only the toolhead
uses Katapult in that procedure.

Other board revisions require separate verification of the MCU, clock,
UART pins and flash layout.
