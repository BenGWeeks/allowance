Schedule recurring Lightning payments from an LNbits wallet to a Lightning address or LNURL-pay endpoint. Choose a minutely, hourly, daily, weekly, monthly or yearly schedule, with amounts in sats or fiat converted at payment time.

A schedule can also sweep: move what is left in one wallet into another wallet of the same account, taking only sats that were there before the scheduled time.

Allowance provides anchored schedules, bounded automatic retries, payment history and diagnostic events. Eligible failed or skipped occurrences can be paid explicitly without changing the regular schedule. Recipient endpoints use a public HTTPS policy; operators with split DNS can configure exact trusted destinations.

Requires LNbits 1.7.0 or later. This native Python extension is available through its custom extension source and is not yet vetted for the official registry.
