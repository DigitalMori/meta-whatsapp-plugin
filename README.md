# ZenShop Meta WhatsApp plugin

Sends order updates on WhatsApp (Business Cloud API) to the customers of [ZenShop](https://github.com/DigitalMori/ZenShop) who ask for them. Customers opt in at checkout and can change their choice from their profile.

## Setup

1. In WhatsApp Manager, get the phone number ID and create the message templates. Every template receives the body variables `{{1}}` first name, `{{2}}` order number, `{{3}}` total.
2. Fill in the plugin settings.
3. In the Meta app, set the webhook callback URL `/api/v1/plugins/meta_whatsapp/webhook` on your public store address, with the same verify token, and subscribe to the field `messages`.
4. Send a test message (`hello_world`) from the **WhatsApp messages** page.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| WhatsApp phone number ID | empty | Id of the sending number, not the number itself. |
| WhatsApp access token | empty | Permanent system user token with `whatsapp_business_messaging`. Stored encrypted. |
| Meta app secret | empty | Verifies webhook calls. Stored encrypted. |
| Webhook verify token | empty | Any long random text. Stored encrypted. |
| Default country code | empty | Added to numbers entered without an international prefix. Empty: the prefix of the store's tax country. |
| Template language | empty | Language of the approved templates, e.g. `en_US`. Empty: the default store language. Set it if your templates use a regional code such as `pt_BR`. |
| Template: order received / payment confirmed / order shipped / order cancelled | empty | Approved template name. Empty: that message is not sent. |
| Template: number verification | empty | Approved template whose first body variable `{{1}}` receives a 6-digit one-time code. **Required** for the opt-in (see below). |
| Graph API version | `v24.0` |  |

## Behaviour

- Messages go only to opted-in customers, for online orders.
- The opt-in is offered once the phone number ID, the token, the verification template and at least one notification template are set.
- The number is verified before consent is recorded: the customer receives a 6-digit code (valid 10 minutes, 5 attempts, one request per minute and at most 3 per number per hour) and types it back. Nobody can enrol a number they do not hold.
- A reply such as `STOP` or `unsubscribe` withdraws consent (needs the webhook).
- Temporary failures are retried (up to 8 attempts); updates older than 2 days are dropped.
- The **WhatsApp messages** page (permission `meta_whatsapp:manage`) shows delivery statuses and retries messages.

## Install

Copy this repository to `app/plugins/meta_whatsapp` of a ZenShop checkout, then enable the plugin from the **Plugins** page and fill in its settings.

## Tests

The tests in `tests/` use ZenShop's fixtures: copy this repository to `app/plugins/meta_whatsapp` of a ZenShop checkout (a copy, not a symlink: the core refuses plugin folders outside `app/plugins`), then run from the ZenShop folder:

```bash
ENVIRONMENT=development python -m pytest -p tests.conftest <path to this repository>/tests
```

## License

GNU Affero General Public License v3.0 (see [LICENSE](LICENSE)), the same as ZenShop.
