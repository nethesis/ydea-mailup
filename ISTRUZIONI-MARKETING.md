# Aggiornare i gruppi Ydea in MailUp

Lo script copia in MailUp i clienti e i prospect di Ydea, cioè quelli dei commerciali impostati nel file `.env`. Lavora sulla lista "Nethesis Marketing" e aggiorna due gruppi:

- **Ydea - Clienti**: aziende con un contratto attivo o una fattura negli ultimi 24 mesi, con i loro contatti.
- **Ydea - Prospect**: aziende di tipo Prospect in Ydea, senza contratti né fatture recenti.

I gruppi si aggiornano da soli ogni martedì mattina, verso le 6 o le 7 ora italiana. Lancia lo script a mano solo se vuoi i gruppi allineati alle ultime modifiche in Ydea prima di un invio.

## Una volta sola

Questa preparazione la fa chi gestisce lo script, non il marketing:

- un computer con Python 3.9 o successivo e una copia di questo repository;
- il file `.env` con le credenziali di Ydea e di MailUp e `MAILUP_LIST_ID="7"`;
- un assistente AI che può eseguire comandi nel terminale di quel computer, per esempio Codex di OpenAI o Claude Code. La chat di ChatGPT nel browser non può farlo.

## Aggiornare i gruppi a mano

1. Apri l'assistente AI nella cartella del repository.
2. Incolla questo messaggio:

   > Nella cartella corrente esegui `./sync_ydea_mailup.py --apply` e aspetta che finisca: ci mette circa 30 minuti.
   > Regole:
   > - non modificare nessun file e non usare altre opzioni;
   > - non mostrare il contenuto di `.env` né dei file `ydea-clienti.*`, che contengono credenziali e dati personali;
   > - se il comando fallisce, non rilanciarlo con altre opzioni. Riporta le ultime 10 righe dell'output.
   >
   > Alla fine dimmi il codice di uscita e riporta le righe che iniziano con `Ydea - Clienti:` e `Ydea - Prospect:`.

3. Leggi la risposta, come descritto sotto.
4. Invia la newsletter ai gruppi "Ydea - Clienti" o "Ydea - Prospect", mai a tutta la lista.

Lancia lo script almeno un'ora prima dell'invio, così c'è tempo di rifarlo se fallisce.

## Leggere il risultato

**È andato bene** se il codice di uscita è 0 e nelle righe dei gruppi trovi:

- `0 not valid`;
- poche rimozioni (`recipients ... removed`), di solito da 0 a qualche decina. Sono le aziende cambiate in Ydea: passate da prospect a cliente, assegnate a un altro commerciale, rinominate `xx`, oppure senza fatture da 24 mesi.

**È fallito** se il codice di uscita non è 0. In questi casi:

| Messaggio nell'output | Cosa è successo | Cosa fare |
|-|-|-|
| `timed out`, `Connection`, `429`, `5xx` | Ydea o MailUp non hanno risposto | Rilancia una volta. Se fallisce ancora, avvisa chi gestisce lo script |
| `over the limit` | Lo script voleva togliere troppe persone dai gruppi e si è fermato senza scrivere nulla | Non rilanciare. Avvisa chi gestisce lo script |
| `not completed after` | MailUp non ha finito l'import in tempo. Nessuno è stato tolto dai gruppi | Rilancia più tardi |
| Codice di uscita 2, oppure `401`, `403`, `login failed` | Credenziali o configurazione da sistemare | Avvisa chi gestisce lo script |

Se lo script fallisce, puoi comunque inviare la newsletter: i gruppi restano quelli dell'ultimo aggiornamento riuscito.

## Da non fare

- Non aggiungere né togliere a mano persone nei gruppi "Ydea - ...". Lo script non le riconosce e i gruppi non sono più allineati a Ydea. Per correggere un'azienda, correggila in Ydea.
- Non lanciare lo script con `--create-groups` o `--max-removals` senza chi gestisce lo script.
- Non inviare a nessuno i file `ydea-clienti.*` né il file `.env`.

Le aziende "da verificare", quelle senza contratti né fatture recenti e non di tipo Prospect, non entrano in nessun gruppo finché il commerciale non le corregge in Ydea.
