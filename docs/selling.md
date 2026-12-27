# Selling

First finish your [seller settings](https://www.discogs.com/settings/seller) on Discogs. It refuses even drafts until every required step is done. According to [its help pages](https://support.discogs.com/hc/en-us/articles/360007808613), in this order:

1. Agree to the Seller Policy, at the top of the page.
2. Enter your name, whether you sell as a hobby or a business, and the address you ship from.
3. Connect a verified PayPal account.
4. Choose your listing currency.
5. Save your Seller Terms.
6. Add at least one complete shipping policy. This is only possible after saving the terms.

Discogs then checks the identity of new sellers, which it says usually takes about a week. Until that's approved, listings you publish stay Pending. You can see them with `listings --status Pending`, and they are included in backups, but they can't be changed until Discogs approves you.

Then ask your assistant, for example:

> *(photos of a cover and label)* List this one, VG+ record, VG sleeve, light hairlines but plays fine.
>
> What could I get for these ten records?
>
> Which of my listings are priced too high?
>
> Which listings haven't sold in a year?

## How listing works

1. Send photos that show the exact pressing: the label, spine or barcode as well as the cover. Give the grade of the record and sleeve yourself, because photos don't show enough.
2. You get a suggested price, what it's based on, and the payout after the Discogs fee.
3. Once you approve, the listing is created as a **draft** that only you can see.
4. It goes on sale only when you ask for it to be published.

For a whole crate, your assistant can prepare a CSV file and create the drafts in one go. The columns are the same as in Discogs' own inventory files.

## How the price check works

Each listing is compared with the best figure available, in this order:

| Figure | Flagged as high | Flagged as low |
| :- | :- | :- |
| Discogs' suggested price for that grade | More than 40% above | More than 30% below |
| Median past sale, all conditions | More than 40% above, or above the highest sale too for near mint and mint | More than 30% below, unless graded VG or lower |
| Lowest listing now, any condition | "Far above cheapest" at 2.5 times or more | Not flagged |

Listings that are priced reasonably but unsold for 180 days are flagged as not moving. These are rules of thumb, and nothing is repriced without your approval.

Discogs' API has no past sales. They come from the public page of each release, so they are only used when your assistant can open web pages.

Discogs treats a listing with a new price as newly posted.

## Commands

You can also run the script yourself:

```
python3 skills/discogs-collection/scripts/seller.py COMMAND
```

| Command | What it does |
| :- | :- |
| `sync` | Copy your listings from Discogs |
| `listings [WORDS]` | Search them by title, comments, location or private notes |
| `quote RELEASE_ID[:GRADE] ...` | Show what a record could sell for |
| `sold RELEASE_ID:LOW:MEDIAN:HIGH ...` | Save past sale prices from a release page |
| `check` | Find prices that need attention |
| `draft RELEASE_ID --price 38 --media VG+` | Create a draft, or many with `--file FILE.csv` |
| `price LISTING_ID:PRICE ...` | Change prices |
| `edit LISTING_ID ...` | Change condition, comments, location, offers or quantity |
| `publish`, `unpublish`, `delete` | Put on sale, take off sale, or delete |
| `backup`, `restore FILE` | Save or put back your listings |

Commands that change Discogs preview first and need `--yes`. They back up all your current listings before the first change. Listings are read 100 per request, so with 5,000 of them that takes about a minute.

## Good to know

- Any currency Discogs supports works. Prices are only compared with figures in the same currency.
- Sold listings can't be edited, so they are never changed or listed again.
- The payout leaves out the Discogs fee on shipping and what your payment provider charges.
- Orders, shipping, messages to buyers and tax are not covered.
