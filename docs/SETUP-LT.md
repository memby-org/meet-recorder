# Meet: įdiegimas naujam žmogui

Meet įrašo susitikimą (tavo mikrofoną ir pokalbio garsą) ir paruošia užrašus: santrauką, sprendimus, užduotis ir visą transkripciją. Veikia su Google Meet, Slack, Zoom ir kitomis programomis. Į pokalbį neprisijungia joks botas.

**Reikia:**
- Mac su Apple procesoriumi (M1 ar naujesnis), macOS 14.2 ar naujesnė
- Gemini API raktas (gauni 3 žingsnyje)
- ~10 minučių

---

## 1. Atsisiųsk ir perkelk į Applications

1. Atsisiųsk: **https://github.com/memby-org/meet-recorder/releases/latest/download/Meet.zip**
2. Atsidaryk **Meet.zip** (du kartus spustelėk). Atsiras **Meet**.
3. **Finder'yje nutempk Meet į Applications aplanką.** Svarbu: jei paleisi iš Downloads, neveiks atnaujinimai.

## 2. Pirmas paleidimas

1. Atidaryk **Meet** iš Applications.
2. Pasirodys „Apple could not verify Meet…“. Spausk **Done** (ne „Move to Trash“).
3. Atidaryk **System Settings → Privacy & Security**, nuslink žemyn ir prie „Meet“ spausk **Open Anyway**, įvesk Mac slaptažodį.
4. Meet atsidarys. Šį žingsnį kartoti nereikės: atnaujinimai įsidiegs patys.

## 3. Gemini raktas

1. Su **darbo** Google paskyra atsidaryk **https://aistudio.google.com/apikey** ir spausk **Create API key**. Raktas turi būti mokamoje (billing) paskyroje, kad Google nenaudotų įrašų savo modeliams mokyti.
2. Meet'e spausk **Settings** (apačioje kairėje).
3. Įklijuok raktą į **Gemini API key**, spausk **Save**, tada **Test**. Turi pasirodyti „Key works…“.
4. **Model** palik kaip yra.
5. **Your name in transcripts**: įrašyk savo vardą.

Raktas saugomas Mac'o Keychain'e. Niekam jo neduok ir nesiųsk Slack'u.

## 4. Google Calendar (nebūtina, bet patogu)

1. Google Calendar → ⚙️ **Settings** → kairėje paspausk **savo kalendorių** → **Integrate calendar**.
2. Nukopijuok **Secret address in iCal format** (ne „Public address“!).
3. Meet → **Settings → Google Calendar** → įklijuok → **Save**.

Pradiniame ekrane matysi artimiausius susitikimus, o prasidedant susitikimui ekrano viršuje Meet pasiūlys įrašyti. Šita nuoroda yra kaip slaptažodis į tavo kalendorių, niekam jos neduok.

## 5. Bandomasis įrašas (būtinai)

1. Įsijunk bet kokį YouTube video (tai bus „pokalbio garsas“).
2. Meet'e spausk **+**, įrašyk pavadinimą „Testas“, spausk **Record**.
3. Leisk abu macOS prašymus:
   - **Microphone** → Allow
   - **System Audio Recording** → Allow (jei neklausia: System Settings → Privacy & Security → **Screen & System Audio Recording** → *System Audio Recording Only* → įjunk **Meet**)
4. Pakalbėk ~20 sekundžių ir spausk **Stop & make notes**.
5. Po ~minutės atsiras užrašai. Patikrink, kad **nėra geltono įspėjimo** ir kad grotuvas groja ir tavo balsą, ir video garsą.

## Kasdien

- **Įrašyti:** **+** → pavadinimas → **Record**, arba spausk susitikimą iš kalendoriaus. Pavadinimą gali keisti ir įrašinėjant (spausk ant jo).
- **Sustabdyti:** **Stop & make notes** (arba Stop ekrano viršuje / meniu juostoje ● raudonas laikmatis).
- **Aplankai:** **＋ New folder** sąrašo apačioje. Susitikimus tempk ant aplanko. Kito susitikimo tokiu pačiu pavadinimu Meet pats įdės į tą patį aplanką.
- **Dalintis:** **Copy summary & tasks** nukopijuoja santrauką ir užduotis, tinka įklijuoti į Slack.
- **Klausyti:** spausk laiką transkripcijoje, pvz. `[12:04]`, ir grotuvas peršoks ten.
- **Ištrinti:** **Delete** perkelia į Šiukšlinę (Trash), galima atstatyti.

## Taisyklės

- **Visada pasakyk dalyviams, kad įrašai.**
- Įrašai ir užrašai saugomi tik tavo Mac'e: `Desktop/MeetingNotes`. Garsas užrašams siunčiamas į Google Gemini.
- Įrašinėjant Meet įrašo **viską, kas groja Mac'e** (taip pat video ir pranešimų garsus).

## Jei kas neveikia

| Problema | Ką daryti |
|---|---|
| Geltonas įspėjimas „microphone recorded silence“ / „almost no audio“ | System Settings → Privacy & Security → **Microphone** ir **Screen & System Audio Recording**: Meet turi būti įjungtas abiejuose. Tada išjunk ir vėl įjunk Meet (Cmd+Q). |
| „No call audio was recorded“ | Tas pats **Screen & System Audio Recording** nustatymas. |
| Atnaujinimas rašo apie „temporary copy“ | Meet paleistas ne iš Applications: išjunk, Finder'yje perkelk į Applications, paleisk iš ten. |
| Užrašai nesukuriami (klaida su modeliu ar raktu) | Settings → **Test** prie rakto. Jei modelis nebeprieinamas, pasirink kitą iš sąrašo po **Model**. |
| Kitkas | Parašyk Pauliui ir prisek ekrano nuotrauką. |
