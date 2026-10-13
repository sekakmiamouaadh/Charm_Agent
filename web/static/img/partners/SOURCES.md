# Manufacturer logo sources

Retrieved 10 September 2026 from the manufacturers' own sites. Artwork is stored locally; no third-party logo service or recreated lettering is used. These are manufacturer marks, not certification badges. An uploaded logo in Django admin takes priority over the bundled artwork.

| Brand | Official page | Artwork |
| --- | --- | --- |
| Control4 | [Smart Home Experience](https://www.control4.com/the-smart-home-experience) | [Official CDN](https://cdn.prod.website-files.com/629926620ba03720384bebb3/67bf3475d24224fcbb657223_C4_Logo_FC.webp), existing `../logo/control4-official.webp` |
| Ubiquiti | [Brand](https://techspecs.ui.com/brand) | `UbiquitiHorizontal-logo-dark.svg` from the [official horizontal logo kit](https://techspecs.ui.com/static/brand/Ubiquiti/logo_horizontal_download.zip); stored as `ubiquiti-wordmark.svg` with empty canvas trimmed from the SVG viewBox |
| Hikvision | [Homepage](https://www.hikvision.com/en/) | Exact `icon-a-HikvisionLogo-R` SVG symbol from the [official icon library](https://www.hikvision.com/etc/clientlibs/it/resources/font/hiknow-font.js), wrapped as a standalone SVG |
| Sonos | [Newsroom](https://newsroom.sonos.com/) | [SVG](https://d21buns5ku92am.cloudfront.net/70256/svg_logo/sonos_black.svg) |
| Cisco | [Newsroom](https://newsroom.cisco.com/) | [SVG](https://newsroom.cisco.com/etc/designs/r/newsroom/clientlibs/clientlib-header/resources/img/cisco-logo.svg) |
| KNX | [Homepage](https://knx.org/) | Exact inline SVG from the `main-header__logo` element |
| Huawei | [Homepage](https://www.huawei.com/en/) | [PNG](https://www.huawei.com/-/media/hcomponent-header/1.0.1.20260519084135/component/img/huawei_logo.png) |
| Crestron | [Homepage](https://www.crestron.com/) | [PNG](https://kenticoprod.azureedge.net/kenticoblob/crestron/media/crestron/generalsiteimages/crestron-logo.png), the site header mark. Retrieved 14 September 2026. Crestron publishes no larger version on its own site, so it is only 178px wide. |
| Lutron | [Homepage](https://www.lutron.com/us/en) | [SVG](https://www.lutron.com/us/themes/custom/lutron/logo-black.svg). Retrieved 14 September 2026. |
| Philips Dynalite | [Homepage](https://dynalite.com/) | [SVG](https://dynalite.com/wp-content/uploads/2025/11/logo_footer.svg), the current Signify Dynalite lockup with dark lettering. Signify is the former Philips Lighting. Retrieved 14 September 2026. |
| TIS | [Homepage](https://www.tiscontrol.com/) | [PNG](https://www.tiscontrol.com/tp_Public/Home/img/TIS-Logo.png). Retrieved 14 September 2026. |
| HDL | [Homepage](https://www.hdlautomation.com/) | [PNG](https://www.hdlautomation.com/Styles/Images/logo_03.png), the site header mark. Retrieved 14 September 2026. |

The homepage shows every mark in its official colours in both themes. For the dark theme, the marks with black or grey lettering each have a reversed copy beside the original, named `*-on-dark`: Control4, Ubiquiti, Hikvision, Sonos, KNX, Huawei, Lutron, Dynalite and TIS. The copies are built by `scripts/build_partner_logos_on_dark.py`, which turns every neutral colour in the artwork white and leaves every brand colour exactly as supplied. That is how these manufacturers present their marks on dark backgrounds. Cisco, Crestron and HDL marks are all colour and need no copy. The original artwork files are unchanged; Ubiquiti's empty canvas is trimmed so the full lockup is readable in the strip. Hikvision uses the complete HIKVISION wordmark in `hikvision-wordmark.svg`. All marks belong to their respective owners.
