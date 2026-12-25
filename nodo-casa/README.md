# Casa Viale

Scadenze di casa, garage, documenti e visto. L'interfaccia è in italiano e le date usano il fuso Asia/Bangkok. L'app non comanda casa, cancello, stampante, rete o crypto.

## Installazione

Questo repository è già lo store Nodo (`umbrel-app-store.yml`, id `nodo`). Se nello store compare Nodo, non va aggiunto di nuovo.

Altrimenti, sull'Umbrel: **App Store → tre puntini → Community App Stores** e incolla l'URL del repository `https://github.com/Patriceyoke/nodo-defi-monitor`.

Poi installa **Casa Viale** (id `nodo-casa`, porta 8795).

Umbrel scarica `ghcr.io/patriceyoke/nodo-casa:1.4.2`. Il proxy punta al contenitore `nodo-casa_web_1`.

In Garage, sopra le scadenze, c'è il blocco Veicoli. I mezzi e i lavori arrivano da `POST /api/vehicles/import` (stesso controllo di `POST /api/import`). Il database nasce vuoto: nel repository non ci sono targhe, nomi, km o officine.

Dopo «Segna pagato» o «Segna fatto», le scadenze non mensili passano alla data successiva. Un rincaro oltre la soglia (di solito +15%) compare in home. La home elenca anche, entro 90 giorni, il visto, il rapporto dei 90 giorni e i documenti in scadenza. Spese mostra le categorie in baht e, accanto, ogni carta nella sua valuta. Baht e dollari non si sommano. Le ultime quattro cifre restano nel database per il confronto degli estratti, e non compaiono nelle pagine né in `GET /api/export`.

Sulla barra in basso, Casa, Garage, Documenti e Visto mostrano un pallino rosso con il numero delle voci ancora aperte e in rosso (entro 7 giorni, oppure già scadute). Giallo e verde non contano. Spese non ha mai il pallino. Il pallino sparisce quando si apre quella scheda, per il resto del giorno in Asia/Bangkok. Se il giorno dopo la voce è ancora da pagare o da fare, il pallino ricompare. Una voce nuova che diventa rossa nello stesso giorno fa ricomparire il pallino. La home `/` non segna le schede come lette. Lo stato letto sta in `casa.db` e resta dopo il ricaricamento.

## Dati

Il database nasce vuoto. Sul dispositivo sta in `/data/casa.db`, in modalità WAL. Il token dell'agente sta in `/data/agent.token` (permessi 600): non viene mostrato, non finisce nei log e non è nell'immagine. Nessuno dei due file è in questo repository.

Ogni importazione riuscita scrive una copia accanto al database (`casa.db.bak.1`, poi `.2` e `.3`). Un estratto identico non riscrive i movimenti. Un elenco vuoto non cancella il mese già salvato.

`GET /api/health` risponde `{"ok": true}`. Il contenitore gira come utente 1000 e il controllo di salute usa quella stessa risposta.
