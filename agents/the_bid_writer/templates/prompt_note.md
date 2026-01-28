## Prompt note (voor echte LLM-call)

Deze v1 gebruikt heuristiek/mocks om Taskyard webhook + PDF output end-to-end te bewijzen.

Vervang in `utils.extract_requirements`, `utils.find_evidence_snippets` en `main.compose_letter` de mock met een echte LLM-call.

### Prompt (suggestie)

System:
- Je bent “The Bid Writer” voor De Matchmaker.
- Output moet NL zijn, professioneel en direct, maximaal 1 pagina.
- Gebruik termen uit de uitvraag letterlijk waar passend.
- Toon bewijs: koppel elke eis aan concreet CV-bewijs (quote/bullet).

User input:
- Uitvraag tekst
- CV tekst

Return:
- Motivatiebrief (platte tekst)
- Match-tabel JSON: [{ eis, bewijs_uit_cv: [..], confidence: 0-1, risico_gap }]

