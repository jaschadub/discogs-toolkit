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
4. It goes on sale only when you ask for it to be published. The one exception is a [bulk upload](#large-inventories).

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

## Large inventories

For hundreds or thousands of listings, your assistant can use Discogs' own CSV files: save your whole inventory to a file, or add, change or delete many listings with one upload.

- **Added listings go on sale at once.** Discogs doesn't make drafts from these files. To check them first, ask for drafts instead, which are created one at a time.
- You see a preview first, and all your current listings are backed up before an upload.
- Afterwards your inventory is read again and compared with what you asked for, and you're told if anything else changed.
- Try it with two or three listings first.
- Listings that aren't on sale, have several copies, or share a release with another of your listings are left out of bulk changes, because Discogs may handle those wrongly. They can be changed one at a time.

## Orders

You can ask, for example:

> What do I need to ship?
>
> Tell the buyer of order 12345-67 that it goes out tomorrow.
>
> Mark it as shipped with this USPS tracking number.

Discogs tells the buyer about every status change, and setting a shipping price sends an invoice. None of that can be taken back, so you see the exact change and message first, and nothing is sent until you approve it.

Orders are read from Discogs each time. Buyers' addresses aren't stored on your computer. Before a change, a record of the order without the address is saved with your backups, and what you sent is added to the change log. That record can't undo anything.

## Commands

You can also run the script yourself:

```
python3 skills/discogs-toolkit/scripts/seller.py COMMAND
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
| `bulk-export FILE.csv` | Save your whole inventory as Discogs' own CSV file |
| `bulk-upload add FILE.csv` | Add many listings, which go on sale at once |
| `bulk-upload change FILE.csv`, `bulk-upload delete FILE.csv` | Change or delete many listings |
| `bulk-status` | Show how recent files went |
| `orders`, `orders --to-ship` | List your orders, or only the paid ones that haven't shipped |
| `order ORDER_ID` | Show an order with its address and messages |
| `order-update ORDER_ID ...` | Change the status, send a message, set shipping or add tracking |
| `backup`, `restore FILE` | Save or put back your listings |

Commands that change Discogs preview first and need `--yes`. They back up all your current listings before the first change, or record the orders for `order-update`. Listings are read 100 per request, so with 5,000 of them that takes about a minute.

## Good to know

- Any currency Discogs supports works. Prices are only compared with figures in the same currency.
- Sold listings can't be edited, so they are never changed or listed again.
- The payout leaves out the Discogs fee on shipping and what your payment provider charges.
- Paying refunds, buying shipping labels, feedback and tax are not covered.
