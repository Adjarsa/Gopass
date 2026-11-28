# Gopass : applications iOS et Android

Les applications sont une enveloppe (Capacitor) autour du site Gopass : elles affichent le site en ligne et ajoutent les notifications push. Toute mise à jour du site est donc visible dans les applications sans nouvelle publication sur les stores. Une nouvelle version des applications n'est nécessaire que si ce dossier `mobile/` change.

- Identifiant des applications : `dz.gopass.app` (dans `capacitor.config.json`, `android/app/build.gradle` et le projet Xcode). **À décider avant la première publication : il ne peut plus changer ensuite.**
- Adresse du site affichée : `server.url` dans `capacitor.config.json`. **À remplacer par votre nom de domaine définitif avant publication** : changer d'adresse plus tard oblige à republier et déconnecte tous les membres.

## Ce que vous devez créer (à votre nom)

| Compte | Sert à | Coût |
| --- | --- | --- |
| Google Play Console | publier sur Android | 25 USD, une fois |
| Apple Developer Program | publier sur iPhone | 99 USD par an |
| Firebase (console.firebase.google.com) | envoyer les notifications | gratuit |

## 1. Essayer l'application Android (sans aucun compte)

À chaque modification de ce dossier, GitHub construit l'application : onglet **Actions** du dépôt, exécution « Application Android », puis **Artifacts** : `gopass-essai-apk`. Téléchargez le fichier sur un téléphone Android et installez-le. Les notifications ne marchent pas encore à ce stade.

## 2. Notifications (Firebase)

1. Créer un projet Firebase. Y ajouter une application **Android** (nom du package `dz.gopass.app`) et une application **iOS** (identifiant `dz.gopass.app`).
2. Télécharger `google-services.json` (Android) et `GoogleService-Info.plist` (iOS). **Ne pas les mettre dans le dépôt.**
3. Android : dans GitHub, Settings > Secrets and variables > Actions, créer le secret `GOOGLE_SERVICES_JSON` avec le contenu de `google-services.json`.
4. iOS : dans Xcode, glisser `GoogleService-Info.plist` dans le dossier `App` (cocher la cible « App »). Dans le compte Apple Developer, créer une clé **APNs** (.p8) et la déposer dans Firebase : Paramètres du projet > Cloud Messaging > Configuration de l'application Apple.
5. Serveur : dans Firebase, Paramètres du projet > Comptes de service > « Générer une nouvelle clé privée ». Copier **tout le contenu** du fichier obtenu dans la variable `FIREBASE_SERVICE_ACCOUNT` du service Railway. Cette clé est secrète : jamais dans GitHub, jamais dans une conversation.

Notifications envoyées : place obtenue depuis la liste d'attente, séance annulée par le studio, rappel dans les deux heures qui précèdent un cours, formule qui expire dans trois jours.

## 3. Publier sur Google Play

1. Créer une clé de signature (une seule fois, à garder précieusement : sans elle, plus de mise à jour possible) :
   `keytool -genkey -v -keystore gopass.jks -keyalg RSA -keysize 2048 -validity 10000 -alias gopass`
2. Dans GitHub, créer les secrets `ANDROID_KEYSTORE_BASE64` (résultat de `base64 -w0 gopass.jks`), `ANDROID_KEYSTORE_PASSWORD` et `ANDROID_KEY_ALIAS` (`gopass`).
3. Relancer « Application Android » dans Actions : l'artifact `gopass-google-play-aab` est le fichier à déposer dans la Play Console.
4. Avant chaque nouvelle version : augmenter `versionCode` (et `versionName`) dans `android/app/build.gradle`.
5. Un compte Google Play personnel récent doit d'abord faire un test fermé (12 testeurs pendant 14 jours) avant la mise en production.

## 4. Publier sur l'App Store

Il faut un Mac avec Xcode (ou un service de compilation en ligne).

1. `cd mobile && npm ci && npx cap sync ios && npx cap open ios`
2. Dans Xcode : cible App > Signing & Capabilities, choisir votre équipe. Vérifier la présence de la capacité **Push Notifications**.
3. Ajouter `GoogleService-Info.plist` (étape 2.4).
4. Product > Archive, puis Distribute App > App Store Connect.
5. Dans le fichier `ios/App/App/App.entitlements`, Xcode remplace `development` par `production` au moment de l'archive.

## Points de vigilance pour la validation

- **Apple refuse parfois les applications qui ne font qu'afficher un site.** Les notifications, le scan du QR code, la caméra et la géolocalisation jouent en votre faveur ; soignez la fiche et les captures d'écran.
- **Paiement** : les crédits donnent accès à des cours suivis en personne. Ce type de service se paie en dehors de l'achat intégré d'Apple, ce que fait Gopass avec Chargily. À confirmer dans les règles en vigueur au moment de la soumission.
- **Suppression de compte** : obligatoire dans l'application, elle existe déjà (Mon pass > Mot de passe et compte).
- **Page de confidentialité** : son adresse est demandée par les deux stores (`/#confidentialite`). À faire relire avant publication.
- **Compte de démonstration** : Apple et Google demandent un identifiant de test pour vérifier l'application. Prévoir un compte membre avec des crédits.

## Régénérer les icônes

Les images sources sont dans `assets/`. Après modification : `npx capacitor-assets generate --iconBackgroundColor '#FF6B35' --splashBackgroundColor '#FFFFFF' --splashBackgroundColorDark '#12263A'`.
