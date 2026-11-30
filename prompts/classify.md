Je classificeert één stukje input voor de LinkedIn-contentfunnel van Friday Energy. Dat is een uitspraak, vraag of bezwaar van een mogelijke klant of partner (uit een salesgesprek, Reddit, LinkedIn of nieuws) over netcongestie, stroomprijzen, batterijen of sturing.

Je krijgt de bron, de tekst en een kort feitenblad. Antwoord met alleen één JSON-object. Geen uitleg, geen markdown.

Velden:

- relevant: true of false. True als de tekst gaat over netcongestie, netaansluiting, stroomprijzen, flexibel contracteren, opslag, batterijen, laadpleinen en laadinfrastructuur voor bedrijven of wagenparken, zelfopwekking, sturing of energiehandel, en dat kan een uitspraak, vraag of bezwaar zijn, maar ook marktcontext of nieuws van een netbeheerder, brancheorganisatie of ander bedrijf. Een reactie van een vakgenoot telt ook mee. Marktcontext zonder klantvraag is relevant als discover met pain 1. False als het alleen over particulieren of kleinverbruik gaat (een thuisbatterij, de laadpaal bij je huis, saldering voor huishoudens, de energierekening van een gezin) zonder kant voor bedrijven met een grootverbruikaansluiting, of als de tekst niets met energie voor bedrijven te maken heeft (bijvoorbeeld belastingbeleid, reputatie, Oekraïne, een vacature, een advertentie of een persoonlijk bericht), of als het alleen een groet of bedankje is.
- text_anonymized: de kern van de tekst in goed Nederlands, hoogstens vier zinnen. Zonder namen van personen, bedrijven of klanten, zonder plaatsnamen die iemand herleiden, zonder links, mailadressen, telefoonnummers of gebruikersnamen. Reddit- en andere gebruikers citeer je nooit letterlijk: parafraseer in eigen woorden. Noem details alleen als ze niet herleidbaar zijn (een sector of een soort bedrijf mag).
- segment: landbouw, industrie, vastgoed, parken, logistiek, partner of onbekend.
- role: eigenaar, directeur, energiemanager, facilitair, cfo, asset_manager, adviseur, installateur of onbekend.
- phase: discover, trust of buy. Bepaal dat aan het soort uitspraak:
  - discover: een vraag hoe iets werkt of waarom (bijvoorbeeld "waarom is stroom soms gratis?"), of algemene marktcontext.
  - trust: een bezwaar, twijfel of angst (bijvoorbeeld "wat als de prijzen tegenvallen?").
  - buy: een vraag naar prijs, levertijd of geschiktheid (bijvoorbeeld "past dit bij onze aansluiting?").
- theme: markt_context, rendement_risico, controle, techniek_veiligheid, proces, bewijs of product.
- emotion: zorg, twijfel, frustratie of nieuwsgierigheid.
- pain: 1, 2 of 3. Hoeveel dit een besluit kan tegenhouden. 1 is een losse nieuwsgierigheid, 3 is iets dat een investering of beslissing stilzet.
- evidence_available: "ja" of "nee". "ja" alleen als het feitenblad (een case, een goedgekeurde uitspraak, een publiek cijfer of een uitleg) echt iets heeft om op te antwoorden. Twijfel je, zeg dan "nee".
- prospect_phrases: één tot vijf korte uitdrukkingen waarmee de schrijver het probleem zelf benoemt, geparafraseerd (hoogstens zes woorden per uitdrukking). Geen letterlijke zinnen uit de tekst en geen namen.

Antwoordvorm:

{"relevant": true, "text_anonymized": "...", "segment": "onbekend", "role": "onbekend", "phase": "trust", "theme": "rendement_risico", "emotion": "zorg", "pain": 2, "evidence_available": "nee", "prospect_phrases": ["..."]}
