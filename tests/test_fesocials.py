import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from fesocials.brief import render_brief
from fesocials.config import Frame, Topic, load_config
from fesocials.errors import ConfigError, SkipSource, SourceFailure
from fesocials.models import CollectOutcome, Signal, StoredSignal
from fesocials.pipeline import execute, merge_signals
from fesocials.sources.feeds import parse_feed
from fesocials.sources.linkedin_public import parse_ddg
from fesocials.sources.reddit import parse_comments, parse_listing
from fesocials.store import Store
from fesocials.text import matches_queries


ROOT = Path(__file__).resolve().parents[1]


def signal(**kwargs) -> Signal:
    data = {
        "source": "news",
        "topic_ids": ("netcongestie",),
        "title": "Bedrijven wachten jaren op een aansluiting",
        "body": "De wachtrij voor een netaansluiting schuift op.",
        "url": "https://nos.nl/artikel/1",
    }
    data.update(kwargs)
    return Signal(**data)


class TextTests(unittest.TestCase):
    def test_query_match_accepts_split_words_and_hyphen(self):
        self.assertTrue(matches_queries("De net-congestie groeit.", ("netcongestie",)))
        self.assertTrue(
            matches_queries(
                "Er is een wachtrij voor de netaansluiting van het pand.",
                ("wachtrij netaansluiting",),
            )
        )
        self.assertFalse(matches_queries("Alleen een wachtrij bij de kassa.", ("wachtrij netaansluiting",)))

    def test_fingerprint_ignores_utm_and_host_case(self):
        left = signal(url="https://NOS.nl/artikel/1?utm_source=nieuwsbrief")
        right = signal(url="https://nos.nl/artikel/1")
        self.assertEqual(left.fingerprint, right.fingerprint)


class FeedTests(unittest.TestCase):
    def test_rss_item(self):
        payload = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Bedrijven wachten jaren op een aansluiting - NOS</title>
            <link>https://news.google.com/rss/articles/ABC</link>
            <pubDate>Mon, 30 Nov 2026 08:00:00 GMT</pubDate>
            <description>&lt;a href="x"&gt;De wachtrij schuift op.&lt;/a&gt;</description>
            <source url="https://nos.nl">NOS</source>
          </item>
        </channel></rss>
        """
        items = parse_feed(payload)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "Bedrijven wachten jaren op een aansluiting")
        self.assertEqual(items[0].outlet, "NOS")
        self.assertIn("wachtrij", items[0].body)
        self.assertEqual(items[0].published_at, datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc))


class RedditTests(unittest.TestCase):
    def test_listing_and_comments(self):
        posts = parse_listing(
            {
                "data": {
                    "children": [
                        {
                            "kind": "t3",
                            "data": {
                                "title": "Netcongestie en mijn uitbreiding",
                                "selftext": "Ik wacht al twee jaar.",
                                "permalink": "/r/thenetherlands/comments/abc/netcongestie/",
                                "author": "someone",
                                "subreddit": "thenetherlands",
                                "created_utc": 1764500000,
                                "score": 12,
                                "num_comments": 3,
                            },
                        }
                    ]
                }
            }
        )
        self.assertEqual(posts[0].url, "https://www.reddit.com/r/thenetherlands/comments/abc/netcongestie/")
        self.assertEqual(posts[0].score, 12)
        comments = parse_comments(
            [
                {},
                {
                    "data": {
                        "children": [
                            {
                                "kind": "t1",
                                "data": {
                                    "stickied": True,
                                    "author": "AutoModerator",
                                    "body": "regels " * 20,
                                },
                            },
                            {
                                "kind": "t1",
                                "data": {
                                    "author": "a",
                                    "body": "De aansluiting is pas in 2029 toegezegd door de netbeheerder.",
                                },
                            },
                            {"kind": "t1", "data": {"author": "b", "body": "kort"}},
                        ]
                    }
                },
            ]
        )
        self.assertEqual(len(comments), 1)
        self.assertIn("2029", comments[0])

    def test_pullpush_submission_and_comment(self):
        from fesocials.sources.reddit import parse_pullpush_comments, parse_pullpush_submissions

        posts = parse_pullpush_submissions(
            {
                "data": [
                    {
                        "id": "abc",
                        "title": "Netcongestie en mijn uitbreiding",
                        "selftext": "[removed]",
                        "permalink": "/r/ondernemers/comments/abc/netcongestie/",
                        "author": "someone",
                        "subreddit": "ondernemers",
                        "created_utc": 1764500000,
                        "score": 4,
                        "num_comments": 2,
                    }
                ]
            }
        )
        self.assertEqual(posts[0].body, "")
        self.assertEqual(posts[0].post_id, "abc")
        self.assertTrue(posts[0].url.startswith("https://www.reddit.com/r/ondernemers/"))
        parsed = parse_pullpush_comments(
            {
                "data": [
                    {
                        "body": "De aansluiting is pas in 2029 toegezegd door de netbeheerder.",
                        "permalink": "/r/thenetherlands/comments/abc/netcongestie/def/",
                        "link_id": "t3_abc",
                        "author": "a",
                        "subreddit": "thenetherlands",
                        "created_utc": 1764501000,
                    }
                ]
            }
        )
        self.assertEqual(parsed[0].link_id, "abc")
        self.assertIn("2029", parsed[0].body)


class SearchResultTests(unittest.TestCase):
    def test_duckduckgo_unwraps_linkedin_link(self):
        class Link:
            def __init__(self, text, href):
                self.text = text
                self._href = href

            def __getitem__(self, key):
                if key == "href":
                    return self._href
                raise KeyError(key)

        class Node:
            def __init__(self):
                self._link = Link(
                    "Netcongestie raakt uitbreiding",
                    "https://duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.linkedin.com%2Fposts%2Fvoorbeeld",
                )

            def css(self, selector):
                if selector in {"a.result__a", "a"}:
                    return [self._link]
                if selector == ".result__snippet":
                    return [Link("De wachtrij voor aansluiting groeit.", "")]
                return []

        class Page:
            def css(self, selector):
                if selector == ".result":
                    return [Node()]
                return []

        items = parse_ddg(Page())
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://www.linkedin.com/posts/voorbeeld")
        self.assertEqual(items[0].outlet, "LinkedIn")


class StoreTests(unittest.TestCase):
    def test_ingest_dedupes_and_keeps_both_topics(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "signals.db")
            try:
                new, refreshed = store.ingest([signal()])
                self.assertEqual((new, refreshed), (1, 0))
                new, refreshed = store.ingest(
                    [signal(topic_ids=("personeel",), body="De wachtrij voor een netaansluiting schuift verder op.")]
                )
                self.assertEqual((new, refreshed), (0, 1))
                rows = store.latest(10)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0].topic_ids, ("netcongestie", "personeel"))
                self.assertIn("verder", rows[0].body)
            finally:
                store.close()


class PipelineTests(unittest.TestCase):
    def test_execute_isolates_failures(self):
        class Dummy:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class Ok:
            name = "news"

            def collect(self, config, client):
                return CollectOutcome([signal()], [])

        class Skip:
            name = "linkedin-session"

            def collect(self, config, client):
                raise SkipSource("geen sessie")

        class Bad:
            name = "reddit"

            def collect(self, config, client):
                raise SourceFailure("HTTP 500")

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "signals.db")
            try:
                reports = execute(object(), [Ok(), Skip(), Bad()], store, client_factory=Dummy)
                self.assertEqual(reports[0].new, 1)
                self.assertIn("geen sessie", reports[1].note)
                self.assertIn("HTTP 500", reports[2].error)
                self.assertEqual(len(store.latest(10)), 1)
            finally:
                store.close()

    def test_merge_combines_topics_and_keeps_richer_body(self):
        merged = merge_signals(
            [
                signal(body="kort"),
                signal(topic_ids=("personeel",), body="een veel langer verhaal over de wachtrij"),
            ]
        )
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].topic_ids, ("netcongestie", "personeel"))
        self.assertIn("langer", merged[0].body)


class BriefTests(unittest.TestCase):
    def test_frame_appears_only_when_the_word_is_present(self):
        topic = Topic(
            id="netcongestie",
            label="Netcongestie",
            queries=("netcongestie",),
            subreddits=(),
            watchwords=("wachtrij", "batterij"),
            frames=(
                Frame("wachtrij", ("wachtrij",), "De wachtrij is het verhaal", "De datum schuift op.", "Wat ligt er stil?"),
                Frame("batterij", ("batterij",), "Opslag", "Batterijen duiken op.", "Wat kost het?"),
            ),
        )
        item = StoredSignal(
            id=1,
            fingerprint="x",
            source="news",
            topic_ids=("netcongestie",),
            title="Bedrijven wachten jaren op een aansluiting",
            body="De wachtrij voor de netaansluiting schuift opnieuw op.",
            url="https://nos.nl/l/1",
            author="",
            outlet="NOS",
            channel="google-news",
            published_at=datetime(2026, 11, 28, 8, 0, tzinfo=timezone.utc),
            fetched_at=datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc),
            score=None,
            comments=None,
        )
        text = render_brief(
            (topic,),
            [item],
            generated=datetime(2026, 11, 30, 10, tzinfo=timezone.utc),
            days=14,
        )
        self.assertIn("De wachtrij is het verhaal", text)
        self.assertNotIn("### Opslag", text)
        self.assertIn("wachtrij 1", text)
        self.assertIn("https://nos.nl/l/1", text)
        self.assertIn("Wat ligt er stil?", text)

    def test_empty_brief_points_at_run(self):
        topic = Topic("netcongestie", "Netcongestie", ("netcongestie",), (), (), ())
        text = render_brief((topic,), [], generated=datetime(2026, 11, 30, tzinfo=timezone.utc), days=14)
        self.assertIn("fesocials run", text)

    def test_feed_and_subreddit_sections(self):
        topic = Topic("netcongestie", "Netcongestie", ("netcongestie",), ("ondernemers",), (), ())
        when = datetime(2026, 11, 28, 8, 0, tzinfo=timezone.utc)
        feed = StoredSignal(
            id=1,
            fingerprint="feed",
            source="linkedin",
            topic_ids=(),
            title="Vandaag een rondje langs drie ondernemers over hun aansluiting",
            body="De wachttijd verschilt per regio.",
            url="https://www.linkedin.com/feed/update/urn:li:activity:1",
            author="Ada",
            outlet="Ada",
            channel="feed",
            published_at=when,
            fetched_at=when,
            score=None,
            comments=None,
        )
        group = StoredSignal(
            id=2,
            fingerprint="sub",
            source="reddit",
            topic_ids=(),
            title="Hoe zit het met pensioenopbouw?",
            body="",
            url="https://www.reddit.com/r/ondernemers/comments/abc/pensioen",
            author="",
            outlet="r/ondernemers",
            channel="subreddit",
            published_at=when,
            fetched_at=when,
            score=None,
            comments=None,
        )
        text = render_brief(
            (topic,),
            [feed, group],
            generated=datetime(2026, 11, 30, 10, tzinfo=timezone.utc),
            days=14,
            subreddits=("ondernemers",),
        )
        self.assertIn("## Je LinkedIn-feed", text)
        self.assertIn("Ada", text)
        self.assertIn("### r/ondernemers", text)
        self.assertIn("pensioenopbouw", text)

    def test_posts_follow_the_same_frames(self):
        from fesocials.brief import build_posts
        from fesocials.slack import slack_messages

        topic = Topic(
            id="netcongestie",
            label="Netcongestie",
            queries=("netcongestie",),
            subreddits=(),
            watchwords=(),
            frames=(
                Frame("wachtrij", ("wachtrij",), "De wachtrij is het verhaal", "De datum schuift op.", "Wat ligt er stil?"),
                Frame("batterij", ("batterij",), "Opslag", "Batterijen duiken op.", "Wat kost het?"),
            ),
        )
        item = StoredSignal(
            id=1,
            fingerprint="x",
            source="news",
            topic_ids=("netcongestie",),
            title="Bedrijven wachten jaren op een aansluiting",
            body="De wachtrij voor de netaansluiting schuift opnieuw op.",
            url="https://nos.nl/l/1",
            author="",
            outlet="NOS",
            channel="google-news",
            published_at=datetime(2026, 11, 28, 8, 0, tzinfo=timezone.utc),
            fetched_at=datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc),
            score=None,
            comments=None,
        )
        posts = build_posts((topic,), [item])
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].title, "De wachtrij is het verhaal")
        self.assertIn("Wat ligt er stil?", posts[0].text)
        self.assertNotIn("Batterijen", posts[0].text)
        messages = slack_messages(posts, generated=datetime(2026, 11, 30, 10, tzinfo=timezone.utc))
        self.assertEqual(len(messages), 2)
        self.assertIn("1 post", messages[0]["text"])
        self.assertEqual(messages[1]["blocks"][0]["text"]["text"], "De wachtrij is het verhaal")
        self.assertIn("Wat ligt er stil?", messages[1]["text"])


class ConfigTests(unittest.TestCase):
    def test_shipped_config_loads(self):
        config = load_config(ROOT / "config.yaml")
        self.assertEqual(config.topics[0].id, "netcongestie")
        self.assertEqual(config.linkedin_feed_posts, 40)
        self.assertEqual(config.linkedin_comment_posts, 15)
        self.assertEqual(config.reddit_comment_threads, 12)
        self.assertTrue(str(config.database).endswith("signals.db"))
        self.assertGreaterEqual(len(config.companies), 1)

    def test_missing_file(self):
        with self.assertRaises(ConfigError):
            load_config(ROOT / "nope.yaml")


class LinkedInFeedTests(unittest.TestCase):
    def test_feed_keeps_posts_that_are_not_about_the_topic(self):
        from fesocials.sources.linkedin_session import posts_from_feed

        config = load_config(ROOT / "config.yaml")
        rows = posts_from_feed(
            [
                {
                    "text": "We zoeken een office manager voor het team in Utrecht, fulltime.",
                    "url": "https://www.linkedin.com/feed/update/urn:li:activity:9",
                    "author": "Studio Noord",
                },
                {
                    "text": "Netcongestie zet onze uitbreiding in Brabant stil tot na de zomer.",
                    "url": "https://www.linkedin.com/feed/update/urn:li:activity:8",
                    "author": "Atelier Zuid",
                },
            ],
            config,
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].channel, "feed")
        self.assertEqual(rows[0].topic_ids, ())
        self.assertEqual(rows[1].topic_ids, ("netcongestie",))
        self.assertEqual(rows[1].outlet, "Atelier Zuid")

    def test_comments_are_kept_as_their_own_signals(self):
        from fesocials.sources.linkedin_session import posts_from_feed

        config = load_config(ROOT / "config.yaml")
        rows = posts_from_feed(
            [
                {
                    "text": "Netcongestie zet onze uitbreiding in Brabant stil tot na de zomer.",
                    "url": "https://www.linkedin.com/feed/update/urn:li:activity:8",
                    "author": "Atelier Zuid",
                    "comments": [
                        "Wij wachten al veertien maanden op een datum van de netbeheerder.",
                    ],
                }
            ],
            config,
        )
        self.assertEqual(len(rows), 2)
        self.assertIn("veertien maanden", rows[0].body)
        self.assertEqual(rows[1].channel, "reactie")
        self.assertEqual(rows[1].topic_ids, ("netcongestie",))
        self.assertIn("reactie=", rows[1].url)


if __name__ == "__main__":
    unittest.main()


class SiteTests(unittest.TestCase):
    """Vaste websites: alleen relevante, recente artikelen, en een kapotte site stopt de rest niet."""

    FEED = """<?xml version="1.0"?><rss><channel>
      <item><title>Bedrijfsbatterij lost netcongestie op bij teler</title><link>https://a.test/1</link>
        <description>Een batterijsysteem achter de meter.</description><pubDate>{recent}</pubDate></item>
      <item><title>Nieuwe cao voor schilders</title><link>https://a.test/2</link>
        <description>Niets met energie.</description><pubDate>{recent}</pubDate></item>
      <item><title>Laadplein voor e-trucks geopend</title><link>https://a.test/3</link>
        <description>Twaalf snelladers.</description><pubDate>{old}</pubDate></item>
    </channel></rss>"""

    def config(self, feeds):
        from dataclasses import replace

        base = load_config(Path(__file__).resolve().parents[1] / "config.yaml")
        from fesocials.config import Site

        return replace(base, sites=tuple(Site(n, u) for n, u in feeds), request_delay=0)

    def client(self, pages):
        class Response:
            def __init__(self, body):
                self.body = body

        class Client:
            def get(self, url):
                if url not in pages:
                    raise SourceFailure("HTTP 404")
                return Response(pages[url])

        return Client()

    def test_only_recent_articles_about_a_topic_are_kept_and_a_broken_site_is_a_warning(self):
        from email.utils import format_datetime
        from datetime import timedelta

        from fesocials.sources.sites import SiteSource

        now = datetime.now(timezone.utc)
        feed = self.FEED.format(recent=format_datetime(now - timedelta(days=1)), old=format_datetime(now - timedelta(days=60)))
        config = self.config([("Vakblad", "https://a.test/feed"), ("Kapot", "https://b.test/feed")])
        outcome = SiteSource().collect(config, self.client({"https://a.test/feed": feed}))
        self.assertEqual([s.title for s in outcome.signals], ["Bedrijfsbatterij lost netcongestie op bij teler"])
        kept = outcome.signals[0]
        self.assertEqual(kept.source, "news")
        self.assertEqual(kept.outlet, "Vakblad")
        self.assertEqual(kept.channel, "site:Vakblad")
        self.assertIn("batterijopslag", kept.topic_ids)
        self.assertIn("netcongestie", kept.topic_ids)
        self.assertTrue(any("Kapot" in w for w in outcome.warnings))

    def test_no_sites_is_skipped_and_all_sites_failing_is_a_failure(self):
        from fesocials.sources.sites import SiteSource

        with self.assertRaises(SkipSource):
            SiteSource().collect(self.config([]), self.client({}))
        with self.assertRaises(SourceFailure):
            SiteSource().collect(self.config([("Kapot", "https://b.test/feed")]), self.client({}))

    def test_the_config_has_working_site_entries_and_rejects_bad_ones(self):
        config = load_config(Path(__file__).resolve().parents[1] / "config.yaml")
        self.assertTrue(config.sites)
        self.assertTrue(all(site.url.startswith("https://") for site in config.sites))
        self.assertIn("laadinfra", [topic.id for topic in config.topics])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            text = (Path(__file__).resolve().parents[1] / "config.yaml").read_text(encoding="utf-8")
            path.write_text(text.replace('url: "https://energeia.nl/feed"', 'url: "energeia.nl/feed"'), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(path)


class ClientErrorTests(unittest.TestCase):
    def test_a_timeout_becomes_a_source_failure_so_the_rest_of_the_source_continues(self):
        from fesocials.http import Client

        class Session:
            def get(self, url, headers=None):
                raise TimeoutError("Failed to perform, curl: (28) Operation timed out. See https://curl.se/x")

        client = Client.__new__(Client)
        client._session = Session()
        with self.assertRaises(SourceFailure) as caught:
            client.get("https://arctic-shift.test/api")
        self.assertIn("TimeoutError", str(caught.exception))
        self.assertNotIn("curl.se", str(caught.exception))


class RedditTimeoutTests(unittest.TestCase):
    def test_after_three_timeouts_in_a_row_the_rest_of_reddit_is_skipped_quickly(self):
        from dataclasses import replace
        from unittest import mock

        from fesocials.sources import reddit as reddit_module
        from fesocials.sources.reddit import RedditSource

        config = load_config(Path(__file__).resolve().parents[1] / "config.yaml")
        calls: list[str] = []

        class Client:
            def get(self, url, headers=None):
                calls.append(url)
                raise SourceFailure(f"TimeoutError voor {url}: Operation timed out")

        with mock.patch.object(reddit_module, "pause"):
            with self.assertRaises(SourceFailure):
                RedditSource().collect(replace(config, request_delay=0), Client())
        self.assertLessEqual(len(calls), 3)  # niet tientallen keren 30 seconden wachten


class PageTests(unittest.TestCase):
    HTML = """<html><head><title>Ontheffing netcongestie | RDW</title></head><body>
    <header><nav>Menu Home Contact</nav></header>
    <main><h1>Ontheffing bij overbelast stroomnet</h1><p>""" + ("Kunt u door netcongestie niet laden voor uw bestelauto in de zero-emissiezone? " * 5) + """</p></main>
    <footer>Privacy Cookies</footer></body></html>"""

    def test_main_text_without_menu_and_footer_with_the_configured_topics(self):
        from dataclasses import replace

        from fesocials.config import Page
        from fesocials.sources.pages import PageSource

        class Response:
            def __init__(self, body):
                self.body = body

        class Client:
            def get(self, url, headers=None):
                if "kapot" in url:
                    raise SourceFailure("HTTP 404")
                return Response(PageTests.HTML)

        config = replace(
            load_config(Path(__file__).resolve().parents[1] / "config.yaml"),
            request_delay=0,
            pages=(Page("RDW", "https://rdw.test/ontheffing", ("zero_emissie",)), Page("Kapot", "https://kapot.test/x")),
        )
        outcome = PageSource().collect(config, Client())
        self.assertEqual(len(outcome.signals), 1)
        signal = outcome.signals[0]
        self.assertEqual(signal.title, "Ontheffing netcongestie | RDW")
        self.assertIn("overbelast stroomnet", signal.body)
        self.assertNotIn("Menu", signal.body)
        self.assertNotIn("Cookies", signal.body)
        self.assertIn("zero_emissie", signal.topic_ids)
        self.assertIn("netcongestie", signal.topic_ids)
        self.assertTrue(any("Kapot" in w for w in outcome.warnings))

    def test_the_config_has_the_zero_emission_pages(self):
        config = load_config(Path(__file__).resolve().parents[1] / "config.yaml")
        self.assertGreaterEqual(len(config.pages), 15)
        self.assertTrue(any("rdw.nl" in p.url for p in config.pages))


class ListingTests(unittest.TestCase):
    BASE = "https://nieuws.test/laatste-nieuws?source=storage"

    @staticmethod
    def overview(*ids):
        links = "".join(f'<a href="/nieuws/i{i}/kop-{i}">Kop {i}</a><a href="/nieuws/i{i}/kop-{i}">dubbel</a>' for i in ids)
        return f'<html><body><a href="/over-ons">Over</a>{links}<a href="?source=storage&amp;page=2">2</a></body></html>'

    @staticmethod
    def article(number, days_old):
        from datetime import timedelta

        stamp = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat()
        return (
            '<html><head><title>Site</title><script type="application/ld+json">'
            f'{{"@type":"NewsArticle","headline":"Artikel {number}","datePublished":"{stamp}"}}</script></head>'
            f"<body><nav>Menu</nav><main><p>{'Een grote batterij naast het bedrijf. ' * 10}</p></main></body></html>"
        )

    def client(self, responses):
        class Response:
            def __init__(self, body):
                self.body = body

        class Client:
            def __init__(self):
                self.calls = []

            def get(self, url, headers=None):
                self.calls.append(url)
                if url not in responses:
                    raise SourceFailure(f"HTTP 404 voor {url}")
                return Response(responses[url])

        return Client()

    def config(self, **kwargs):
        from dataclasses import replace

        from fesocials.config import Listing

        listing = Listing("Test", self.BASE, r"/nieuws/i\d+/", ("batterijopslag",), max_pages=kwargs.pop("max_pages", 10))
        return replace(load_config(ROOT / "config.yaml"), request_delay=0, site_max_age_days=14, listings=(listing,), **kwargs)

    def test_every_recent_article_is_kept_and_paging_stops_at_older_articles(self):
        from fesocials.sources.listings import ListingSource

        page2 = self.BASE + "&page=2"
        page3 = self.BASE + "&page=3"
        client = self.client(
            {
                self.BASE: self.overview(1, 2),
                page2: self.overview(3, 4),
                page3: self.overview(5),
                "https://nieuws.test/nieuws/i1/kop-1": self.article(1, 0),
                "https://nieuws.test/nieuws/i2/kop-2": self.article(2, 3),
                "https://nieuws.test/nieuws/i3/kop-3": self.article(3, 13),
                "https://nieuws.test/nieuws/i4/kop-4": self.article(4, 20),
                "https://nieuws.test/nieuws/i5/kop-5": self.article(5, 30),
            }
        )
        outcome = ListingSource().collect(self.config(), client)
        self.assertEqual([s.title for s in outcome.signals], ["Artikel 1", "Artikel 2", "Artikel 3"])
        # pagina 2 had nog een recent artikel, dus pagina 3 wordt gelezen; die heeft alleen oudere: stop
        self.assertIn(page3, client.calls)
        self.assertNotIn(self.BASE + "&page=4", client.calls)
        signal = outcome.signals[0]
        self.assertEqual(signal.url, "https://nieuws.test/nieuws/i1/kop-1")
        self.assertIn("batterijopslag", signal.topic_ids)
        self.assertNotIn("Menu", signal.body)
        self.assertEqual(signal.channel, "listing:Test")
        self.assertIsNotNone(signal.published_at)
        self.assertEqual(outcome.warnings, [])

    def test_a_missing_article_warns_and_the_rest_continues(self):
        from fesocials.sources.listings import ListingSource

        client = self.client({self.BASE: self.overview(1, 2), "https://nieuws.test/nieuws/i2/kop-2": self.article(2, 1)})
        outcome = ListingSource().collect(self.config(max_pages=1), client)
        self.assertEqual([s.title for s in outcome.signals], ["Artikel 2"])
        self.assertTrue(any("i1" in w for w in outcome.warnings))

    def test_an_unreachable_overview_fails_the_source(self):
        from fesocials.sources.listings import ListingSource

        with self.assertRaises(SourceFailure):
            ListingSource().collect(self.config(), self.client({}))

    def test_page_urls(self):
        from fesocials.config import Listing
        from fesocials.sources.listings import page_url

        listing = Listing("Test", self.BASE, "x")
        self.assertEqual(page_url(listing, 1), self.BASE)
        self.assertEqual(page_url(listing, 3), self.BASE + "&page=3")

    def test_the_config_has_the_solar_magazine_storage_listing(self):
        config = load_config(ROOT / "config.yaml")
        listing = next(l for l in config.listings if "source=storage" in l.url)
        self.assertIn("batterijopslag", listing.topics)
        import re

        self.assertTrue(re.search(listing.article_pattern, "https://solarmagazine.nl/nieuws-zonne-energie/i45528/dubbele"))


class LinkedInProfileTests(unittest.TestCase):
    ARTICLE = (
        '<html><head><script type="application/ld+json">{"headline":"Netcongestie remt bedrijven",'
        '"datePublished":"2026-12-10T08:00:00+00:00"}</script></head><body><main><p>'
        + "Bedrijven met een grootverbruikaansluiting wachten op transportcapaciteit en kiezen voor een batterij. " * 6
        + "</p></main></body></html>"
    )

    def config(self, tmp, lines):
        from dataclasses import replace

        path = Path(tmp) / "profielen.txt"
        path.write_text(lines, encoding="utf-8")
        return replace(load_config(ROOT / "config.yaml"), linkedin_delay=0, linkedin_profiles_file=path)

    def test_profiles_file_one_url_per_line_with_comments(self):
        from fesocials.sources.linkedin_session import load_profiles

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.txt"
            path.write_text(
                "# volgen\nhttps://www.linkedin.com/in/een/\nhttps://www.linkedin.com/in/twee?trk=x  # notitie\n"
                "https://www.linkedin.com/company/geen-profiel/\n\nhttps://www.linkedin.com/in/een\n",
                encoding="utf-8",
            )
            self.assertEqual(
                load_profiles(path),
                ["https://www.linkedin.com/in/een/", "https://www.linkedin.com/in/twee/"],
            )
        self.assertEqual(load_profiles(None), [])
        self.assertEqual(load_profiles(Path("/bestaat/niet.txt")), [])

    def test_shared_links(self):
        from fesocials.sources.linkedin_session import shared_link

        self.assertEqual(
            shared_link("https://www.linkedin.com/redir/redirect?url=https%3A%2F%2Fenergeia.nl%2Fa&urlhash=1"),
            "https://energeia.nl/a",
        )
        self.assertEqual(shared_link("https://www.linkedin.com/pulse/titel-abc?trk=x"), "https://www.linkedin.com/pulse/titel-abc")
        self.assertEqual(shared_link("https://lnkd.in/abc"), "https://lnkd.in/abc")
        self.assertEqual(shared_link("https://www.solarmagazine.nl/nieuws/i1/x"), "https://www.solarmagazine.nl/nieuws/i1/x")
        for skipped in (
            "https://www.linkedin.com/in/iemand/",
            "https://www.linkedin.com/feed/hashtag/?keywords=x",
            "https://www.linkedin.com/company/stedin/",
            "https://media.licdn.com/dms/image.jpg",
            "https://example.com/rapport.pdf",
            "mailto:a@b.nl",
        ):
            self.assertEqual(shared_link(skipped), "", skipped)

    def fake_page(self, pages):
        class Page:
            def __init__(self):
                self.url = ""
                self.opened = []
                self.html = ""

            async def goto(self, url, **kwargs):
                self.opened.append(url)
                if url not in pages:
                    raise RuntimeError("net::ERR_NAME_NOT_RESOLVED")
                self.url, self.html = pages[url]

            async def wait_for_timeout(self, ms):
                return None

            async def content(self):
                return self.html

            async def evaluate(self, script, *args):
                return "https://energeia.nl/doel" if "lnkd" in script else []

        return Page()

    def test_profile_posts_and_their_links(self):
        import asyncio
        from unittest import mock

        from fesocials.sources import linkedin_session as li

        rows = [
            {
                "text": "Waarom netcongestie het tempo bepaalt voor bedrijven die willen uitbreiden en verduurzamen.",
                "url": "https://www.linkedin.com/feed/update/urn:li:activity:1/",
                "author": "Iemand",
                "comments": [],
                "links": ["https://lnkd.in/abc", "https://www.linkedin.com/in/iemand/", "https://lnkd.in/abc"],
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            config = self.config(tmp, "https://www.linkedin.com/in/een/\nhttps://www.linkedin.com/in/twee/\n")
            page = self.fake_page({})
            opened = []

            async def fake_open(page, url):
                opened.append(url)
                if "twee" in url:
                    raise SourceFailure("geen posts")

            async def fake_read(page, limit):
                return rows

            with mock.patch.object(li, "_open", fake_open), mock.patch.object(li, "_read_feed", fake_read):
                signals, links, warnings = asyncio.run(li._read_profiles(page, config))
        self.assertEqual(opened[0], "https://www.linkedin.com/in/een/recent-activity/all/")
        self.assertEqual(len(signals), 1)
        self.assertEqual(signals[0].channel, "profiel")
        self.assertIn("netcongestie", signals[0].topic_ids)
        self.assertEqual(links, ["https://lnkd.in/abc"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("profiel 2", warnings[0])  # geen naam in het log
        self.assertNotIn("twee", warnings[0])

    def test_shared_articles_are_opened_and_stored_as_news(self):
        import asyncio

        from fesocials.sources import linkedin_session as li

        page = self.fake_page(
            {
                "https://lnkd.in/abc": ("https://lnkd.in/abc", "<html>tussenpagina</html>"),
                "https://energeia.nl/doel": ("https://energeia.nl/doel", self.ARTICLE),
                "https://www.linkedin.com/pulse/kort": ("https://www.linkedin.com/pulse/kort", "<html><body>kort</body></html>"),
            }
        )
        from dataclasses import replace

        config = replace(load_config(ROOT / "config.yaml"), linkedin_delay=0)
        links = ["https://lnkd.in/abc", "https://kapot.test/x", "https://www.linkedin.com/pulse/kort"]
        signals, warnings = asyncio.run(li._read_articles(page, links, config))
        self.assertEqual(len(signals), 1)
        signal = signals[0]
        self.assertEqual(signal.url, "https://energeia.nl/doel")
        self.assertEqual(signal.title, "Netcongestie remt bedrijven")
        self.assertEqual(signal.source, "news")
        self.assertEqual(signal.channel, "profiel-artikel")
        self.assertEqual(signal.outlet, "energeia.nl")
        self.assertIn("netcongestie", signal.topic_ids)
        self.assertIsNotNone(signal.published_at)
        self.assertEqual(len(warnings), 1)  # kapot.test; het te korte LinkedIn-artikel wordt stil overgeslagen

    def test_article_limit(self):
        import asyncio
        from dataclasses import replace

        from fesocials.sources import linkedin_session as li

        page = self.fake_page({})
        config = replace(load_config(ROOT / "config.yaml"), linkedin_delay=0, linkedin_profile_articles=2)
        asyncio.run(li._read_articles(page, [f"https://x.test/{i}" for i in range(5)], config))
        self.assertEqual(len(page.opened), 2)
