# TUSIM Postmaker development history

These 13 milestones follow the original merge order. The numbers refer to pull requests in the private project. Each link compares the corresponding commits in the sanitized history. The original review pages stay private.

| Original PR | Engineering change | Code comparison |
| --- | --- | --- |
| 1 | Added Afisha.ru and Ticketscloud adapters, cancellation and description checks. | [View changes](https://github.com/razumovskiss/tusim-postmaker/compare/0f9e344bf354106e4ba5cdd53970330b0413ce71...7d0cc33495e14d9e7f32a993567d6967dba3e06d) |
| 3 | Added rescheduling, promo codes and retry support for QTickets lookups. | [View changes](https://github.com/razumovskiss/tusim-postmaker/compare/c12bc71fcc1ad6bdfd4034bf226db0fd26538e3a...5c4ef581992bed1e2ce1220f89c6a68006c6bad4) |
| 2 | Introduced optional group moderation with a local TG-Spam process. | [View changes](https://github.com/razumovskiss/tusim-postmaker/compare/077410faf7b3b4604f376efab90ebc489e758619...baeaddd9bdd9ea52d30a2296f1bb2e3631e4c8c3) |
| 4 | Separated moderator permissions from editorial roles and added private ban review. | [View changes](https://github.com/razumovskiss/tusim-postmaker/compare/41091ac1509b5a187027f4695756ed66abf75fd2...87e7489fe4b772dad51279944ee28e3b1a691faf) |
| 5 | Added owner feedback with 15-day retention and explicit label removal. | [View changes](https://github.com/razumovskiss/tusim-postmaker/compare/6bfd23bb59cdc9b23a9de15cea10738c64ef2026...659c0786833f4a5e18954d7029a8b7ae8cbc87af) |
| 6 | Ported the classifier integration to Linux and added a systemd unit. | [View changes](https://github.com/razumovskiss/tusim-postmaker/compare/76b53c4b93c11821685048d5e50f6d5657e7f617...36250fcfbd3b386edac7db74221354a2bc0f7573) |
| 7 | Introduced role-aware command menus and recovery after classifier failures. | [View changes](https://github.com/razumovskiss/tusim-postmaker/compare/63bc96ae44a8da237deed90bdfb90b47f850756c...711c7fd1bf1efe75e8cb2c6446276a026977aafe) |
| 8 | Added venue aliases and per-poster navigation to the previous step. | [View changes](https://github.com/razumovskiss/tusim-postmaker/compare/51c37aa4f3a867e72b576126f374c112e1613536...1dcd360a17efb4bef719e79d8f9aad58446a872f) |
| 9 | Added offer detection and counters for inspecting moderation decisions. | [View changes](https://github.com/razumovskiss/tusim-postmaker/compare/8ed4009aca22e0a22586f83412d3faba123746f3...53dbe490d531c699e4ad2ae9bab2237e12576894) |
| 10 | Normalized line breaks and improved detection of paid shift advertisements. | [View changes](https://github.com/razumovskiss/tusim-postmaker/compare/4a44ce07f8ffaf8246eedc4210cf67a4a5afe77a...e23bfc440ecc7d3680a01a64d264a13aef77a2bf) |
| 11 | Added a local RuBERT worker and checks for guest comments. | [View changes](https://github.com/razumovskiss/tusim-postmaker/compare/7737ada08e8dd9d718061b0c8fd2d04150813e3c...fb77846e0dcd7706be7093189e96a39d52186df0) |
| 12 | Added optional external review for ambiguous ads with a persistent daily quota. | [View changes](https://github.com/razumovskiss/tusim-postmaker/compare/f53b46ac2d99d3c548d08cb0db384c572e3538e2...a33a38114bae429fe042de6686ea5980ebae31f8) |
| 13 | Tracked repeated offers across discussions and recorded deletion receipts separately. | [View changes](https://github.com/razumovskiss/tusim-postmaker/compare/f62da841452b9426c0cabc4136d869655451e23b...634ed803a424621546f78bbb1bae4bf49c5cc0d5) |

## After the original merges

Later commits introduced the separate Han deletion rule, refined the 20–50 word description contract, added an offline demo and configured CI for Windows and Ubuntu.

## Inspect the history offline

Run the following command at the repository root to see the merge sequence.

```sh
git log --first-parent --merges --oneline --reverse
```

[Back to TUSIM Postmaker](../README.md)
