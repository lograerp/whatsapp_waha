/* @odoo-module */

import { discussSidebarChannelIndicatorsRegistry } from "@mail/discuss/core/public_web/discuss_sidebar_categories";

discussSidebarChannelIndicatorsRegistry.add(
    "waha_whatsapp",
    {
        predicate: (store) => store.discuss.waha_whatsapp.threads.some((thread) => thread?.is_pinned),
        value: (store) => store.discuss.waha_whatsapp,
    },
    { sequence: 25 }
);
