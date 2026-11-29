# Predictor crawl monitoring

Grafana, Loki, and Alloy listen on the Predictor server’s loopback interface. To open Grafana, run this from a machine with SSH access and leave the terminal open.

```sh
ssh -N -L 13000:127.0.0.1:3000 root@predictor.03dorixona.uz
```

Open [Grafana](http://127.0.0.1:13000/d/predictor-crawl/predictor-crawl-diagnostics) and sign in using the Grafana admin account. The initial Grafana password is in the root-readable file `/etc/grafana/predictor-bootstrap.env` on the server. In the **Predictor crawl diagnostics** dashboard, set **Log regex** to `crawl_run=38` or `crawl_product=226` to focus on one run or product. Historical messages may use `run_id` and `product_id`.

- **Crawl timeline** shows agent dispatch and replies, parsed search counts, matching rejections, pharmacy parsing and saved offers.
- **HTML evidence** shows the received response size, bounded public price tags from search pages and product/price excerpts reconstructed from parser output. Private page markup, scripts, cookies and screenshots are excluded.
- **AI extraction and evidence validation** shows model requests, responses and token counts where available, proposed product names and prices, and validation outcomes. The ordinary extension path parses prices deterministically. AI search-term suggestions and actual AI extraction are logged as separate events.

Alloy forwards explicit `collection stage=` records from the Predictor journal. Loki keeps seven days of logs.
