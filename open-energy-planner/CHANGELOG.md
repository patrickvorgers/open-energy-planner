## 0.4.0

## Updating Open Energy Planner

1. In Home Assistant, open **Settings > Marketplace > Open Energy Planner** and check the integration update. If the matching version is missing, open the repository menu and choose **Refresh information** as an administrator.
2. In **Settings > Apps > Open Energy Planner**, check the planner app update. Install both components from their respective channels at the same release version and build.
3. Restart Home Assistant to load the updated integration, then verify the app and integration are connected.

For administrator-managed installations, use the original update channel and a matched app and integration bundle.

[Installation and update guide](https://patrickvorgers.github.io/open-energy-planner/docs/users/install/#updates-and-existing-installations)

## Multilanguage support

<img align="right" width="225" src="https://github.com/user-attachments/assets/5612e36c-7d7f-41c7-ab05-49af825155d8" alt="The EN language button next to the version number in the Open Energy Planner sidebar">

Open Energy Planner is available in English and Dutch. It can follow Home Assistant’s language, or you can select **English** or **Nederlands** using the language button next to the version number at the bottom of the sidebar. On mobile, open the navigation menu first.

<br clear="both">

## Database upgrade

Open Energy Planner needs about **40% less storage** after the database upgrade. Actual savings depend on the data in your installation. The upgrade starts automatically when the app starts. The upgrade screen shows progress and offers recovery options if the upgrade needs attention. Allow the upgrade to finish before using the app.

## Battery planning

Set a **Maximum state of charge** for each battery. The default is 100%. If a battery is already above its configured limit, OEP can use the stored energy and waits until the state of charge falls within the limit before planning more charging. Periodic calibration can still charge to 100%.

## Appliance cycles

- Cycle learning can keep a run together across a quiet period if learned profiles and measured power confirm that the same run resumed.
- **Insights > Appliance cycles** shows the cycle count and the progress of hourly history processing alongside the existing profile.
- Profile learning can continue while a plan is calculated and published.

## Planning notifications

When a change to an appliance task, EV charging or heating makes a calculation outdated, the notification explains why OEP discarded the result and tells you that recalculation is automatic. It identifies the affected equipment or task when the planning data supports that detail.
