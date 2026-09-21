/* @odoo-module */

import { Component } from "@odoo/owl";
import { discussSidebarChannelIndicatorsRegistry } from "@mail/discuss/core/public_web/discuss_sidebar_categories";

export class WahaDiscussSidebarChannelIndicator extends Component {
    static template = "waha.WahaDiscussSidebarChannelIndicator";
    static props = ["thread"];
}

discussSidebarChannelIndicatorsRegistry.add(
    "waha_whatsapp",
    WahaDiscussSidebarChannelIndicator,
    { sequence: 25 }
);
