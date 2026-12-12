# Guide du client pilote

## Nouveaux outils — V3.0.0 bêta

Depuis **Outils V3**, choisissez Montage vidéo, Transcription, Sous-titres ou
Extraits audio. Importez plusieurs sources, vérifiez leurs associations avec
les fonds et les textes, puis réglez les opérations de chaque ligne. Sélectionnez
les projets à lancer et validez leur devis. Le traitement continue lorsque le
navigateur est fermé ; une ligne en attente de relecture ne bloque pas les autres.

Pour les sous-titres, vous pouvez fournir un TXT, SRT ou VTT. Relisez les textes
et leurs temps, en priorité les passages signalés comme incertains. La correction
IA propose des modifications : acceptez-les ou gardez votre texte avant de
continuer. Écoutez aussi les extraits et ajustez leurs limites et titres ; chaque
sortie reste strictement inférieure à trois minutes.

Téléchargez les résultats, le ZIP du lot ou une archive `.dars`. Celle-ci
conserve les médias, paramètres et résultats disponibles pour reprendre le
travail. Téléchargez-la avant l'expiration affichée. Un projet incomplet
réimporté demande un nouveau devis avant de continuer ; l'import ne lance rien.
Vous pouvez aussi transmettre un résultat à un autre outil directement.

Le **Guide V3** de l'accueil détaille ces étapes. La **Vidéo V2** présente
l'ancien parcours, qui reste accessible. La publication sociale sera ajoutée
dans une phase ultérieure.

## Première connexion

1. Ouvrez l'adresse HTTPS transmise par l'administrateur.
2. Ouvrez l’invitation reçue par e-mail et choisissez votre mot de passe. Le
   compte ne peut pas être utilisé avant cette vérification.
3. Connectez-vous avec votre adresse e-mail et ce mot de passe. En cas d’oubli,
   utilisez le lien « Mot de passe oublié ? » sur la page de connexion.

Dars Manager fonctionne dans le navigateur sous Windows, macOS et Linux. Il
n'est pas nécessaire d'installer l'application ni un moteur de traitement.

## Produire un premier cours

1. Créez un projet depuis la vue d'ensemble.
2. Ouvrez-le et choisissez le fichier audio.
3. Vérifiez l'estimation de coût ; confirmez-la si un seuil est atteint.
4. Lancez le traitement. Vous pouvez fermer la page : le worker cloud continue.
5. Retrouvez l'avancement dans **Traitements** après votre reconnexion.
6. Choisissez la transcription et, si vous le souhaitez, le chapitrage. Sans
   chapitrage, donnez un titre au cours entier.
7. Dans **Création Audio**, corrigez les titres et sélectionnez vos extraits.
   Dans **Sous-titres**, corrigez ou traduisez le texte si nécessaire ; la
   correction IA affiche un coût estimé avant lancement.
8. Facultatif : dans **Ajustement Audio**, préparez et écoutez une version montée
   de votre extrait (voir ci-dessous).
9. Dans **Création Vidéo**, choisissez le visuel et l’option d’incrustation des
   sous-titres. Téléchargez ensuite les résultats ou l’archive `.dars`.

## Ajustement Audio — V3

L’extrait original et ses sous-titres corrigés restent disponibles. Chaque
montage crée une version distincte, que vous choisissez après l’avoir écoutée.

1. Indiquez le début et la fin d’un passage à retirer, ou utilisez **Détecter
   les silences**. Écoutez les propositions avant de les appliquer : la coupe
   conserve 0,15 seconde de respiration de chaque côté du silence.
2. Réglez le volume et les fondus d’entrée et de sortie. La normalisation est
   facultative ; le niveau est limité pour éviter la saturation.
3. Si nécessaire, importez un complément vocal en introduction ou conclusion.
   Ajoutez son texte pour l’afficher dans les sous-titres de la vidéo. Ce texte
   n’est pas transcrit automatiquement.
4. Cliquez sur **Créer une nouvelle version**, écoutez le résultat, puis sur
   **Utiliser cette version**. **Revenir à l’original** permet de changer ce
   choix ; **Reprendre les réglages** prépare un nouveau montage.
5. Continuez vers la vidéo. Les sous-titres corrigés suivent les coupes et le
   décalage apporté par l’introduction. Relisez le rendu avant diffusion.

L’archive `.dars` d’un montage conserve l’extrait de base, la version ajustée,
les réglages, la voix importée et les sous-titres. Elle permet de reprendre le
montage après réimportation. Téléchargez-la avant l’expiration des médias.
Les ajustements audio ne lancent pas de transcription ni de correction IA.

## Conservation et confidentialité

Une archive `.dars` temporaire est créée automatiquement après les étapes
terminées et les corrections enregistrées. Lors d’un retour sur le cours,
Dars Manager propose de télécharger la dernière archive disponible. Ce n’est
pas une sauvegarde durable : elle expire par défaut après sept jours.

Les médias de travail sont temporaires et leur date d'expiration est affichée.
Téléchargez les fichiers à conserver avant cette date. Les comptes, projets,
états de traitement, coûts et mesures d'impact restent enregistrés afin de
restaurer le dashboard et produire des relevés auditables.

Un utilisateur ne peut consulter que ses projets, médias, traitements,
templates et relevés. La clé du fournisseur IA n'est jamais envoyée au
navigateur.

## Coûts

La rubrique **Coûts** présente les montants confirmés, estimés, payés et
éventuellement financés par la communauté. Les relevés CSV et PDF sont
téléchargeables par mois. Aucun paiement en ligne n'est réalisé dans la bêta ;
les règlements sont enregistrés manuellement par l'administrateur.

## Signaler un problème

Indiquez à l'administrateur :

- l'heure approximative ;
- le projet et l'action effectuée ;
- le message affiché ;
- la valeur `X-Request-ID` si elle est visible dans les outils réseau du
  navigateur ;
- aucun mot de passe, aucune clé API et aucun contenu confidentiel inutile.
