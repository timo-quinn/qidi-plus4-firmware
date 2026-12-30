# Plus4 mainline firmware configurations

The [Plus4 Unofficial builder](../README.md) uses
six Kconfig fragments to build matching applications and bootloaders from
source. The board settings come from two reference Plus4 printers examined
on 2026-07-13, one with a Box on firmware 1.8.2 and one without on 1.7.3.

| Image | MCU | Image address | Transport |
| --- | --- | --- | --- |
| Mainboard Katapult (experimental) | STM32F401XC, 8 MHz crystal | `0x08000000` | USART1, 500000 baud |
| Mainboard Klipper | STM32F401XC, 8 MHz crystal | `0x08008000` | USART1, 500000 baud |
| Toolhead Katapult | STM32F103XE, 8 MHz crystal | `0x08000000` | USART1 PB7/PB6, 500000 baud |
| Toolhead Klipper | STM32F103XE, 8 MHz crystal | `0x08002000` | USART1 PB7/PB6, 500000 baud |
| Box Katapult (experimental) | STM32F401XC, 8 MHz crystal | `0x08000000` | USB PA11/PA12 |
| Box Klipper (experimental) | STM32F401XC, 8 MHz crystal | `0x08008000` | USB PA11/PA12 |

The independent layout reserves 32 KiB each for mainboard and Box Katapult
and 8 KiB for toolhead Katapult. The two STM32F401s use different transports.
The builder checks those routes both in Kconfig and in the compiled protocol
dictionaries. It expects the pinned Klipper build's compressed protocol
dictionary in each application and checks Katapult's MCU string and USB
descriptor against the selected target. These checks catch board mix-ups.
They cannot establish that the right physical board is connected.
Never interchange the images. The Box fragment keeps the
eight indicator outputs low on startup, matching the
[reference MCU inventory](../../docs/firmware/LIVE-HARDWARE-INVENTORY.md).
See the [flash layout evidence](../../docs/firmware/FIRMWARE-FLASHING.md).
The independent MCU set has no hardware validation. Do not flash this alpha.

The separate [migration CLI](../../tools/migration/qidi_plus4.py) builds
three images. Its mainboard Klipper application starts at the same
address and uses QIDI's resident 32 KiB bootloader. Only the toolhead
uses Katapult in that procedure.

The Box build uses upstream USB, button polling, I²C and SPI. It lacks
QIDI's custom RFID and IRQ commands. The [Box driver](../box/README.md)
uses the upstream interfaces by default. Do not use this image with the
stock Box controller. No screen resource or probe firmware is built here.

Other board revisions require separate verification of the MCU, clock,
UART pins and flash layout.
