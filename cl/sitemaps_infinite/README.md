# Short description of the sitemaps_infinite app

The sitemaps_infinite app is based on the SQL `cursor pagination` approach implemented in the `django-cursor-pagination` app.

## Idea

Cursor pagination allows to paginate huge database tables without using `OFFSET` SQL instruction, that makes the select very slow or even impossible when the number of records is very big. On the contrary, cursor pagination works in the constant time, no matter what page is being selected.

## Implementation

The app provides a custom `InfinitePaginatorSitemap`, which uses `CustomCursorPaginator` to store pagination metadata in the cache backend. Sitemap classes for document types with very large numbers of records should inherit from this class.

Since cursor pagination cannot use traditional page-number-based pagination, sitemap pages are generated sequentially through a pre-generation process rather than on demand using page-number parameters.

Pre-generated pages and their metadata are stored using the helpers in `cl/sitemap.py`, in the same cache backend and under the same keys used by the section view when rendering pages on demand: S3 in production and the database cache in development and tests.

Each page is keyed by its section and page number (sitemap.v1.<section>.<page>), rather than by the URL serving it. This keeps cached pages independent of the route, allowing a section to retain its cached pages even if its URL changes.

All pages use the 180-days: cache prefix, but each object has its own expiration: 180 days for full pages and one day for the trailing partial page.

A separate route is defined for sitemaps_infinite pages to distinguish them from regular sitemap pages.

### Details

The document type should have a unique key with the index, that is used for the cursor iteration. By default the primary key is used for that purpose.

The generation command sequentially takes sitemap sections and iterate all pages in each section until the files limit is hit, to decrease the impact on the database and cache.
The last section and cursor, and each section's page count, are saved in Redis (the `large-sitemaps:cursor` and `large-sitemaps:num_pages` hashes), and the next command invocation continues the generation from there.

This command should be called periodically to make sure the new pages are added or the existing ones are updated properly. Pass `--use-replica` to read the items from the scanning replica, the `scanning-replica` database configured through the `DB_SCANNING_REPLICA_*` environment variables, instead of the primary; the flag is refused where that database isn't configured.

### Settings

The main settings are:
`cl/sitemaps_infinite/urls.py`:
  - `pregenerated_sitemaps` contains the list of infinite sitemaps classes that should use pregenerated approach, they are served via the `large-sitemap*` routes.

`.env`:
  - `SITEMAPS_FILES_PER_CALL` - The number of sitemap 'files' (pages) to cache per single sitemap generation call (10 by default)

The domain of the sitemap urls is retrieved from the `django.contrib.sites` current site.

The `DocketSitemap` from `cl/opinion_page` app is currently implemented as an example.

You need to submit the new `/large-sitemap.xml` url to google.com in order to index all the large sitemaps, generated using this module.
