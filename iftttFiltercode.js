/* 
 * Used in the IFTTT web tool to parse notifications
 */

// Parse the incoming JSON payload
const payload = JSON.parse(MakerWebhooks.jsonEvent.JsonPayload);

// Check messageType and customize the notification
switch (payload.alertType) {
    case "tvoc":
        IfNotifications.sendRichNotification.setTitle("VOC Alert");
        IfNotifications.sendRichNotification.setMessage(`${payload.alertValue}`);
        break;

    case "eco2":
        IfNotifications.sendRichNotification.setTitle("CO2 Alert");
        IfNotifications.sendRichNotification.setMessage(`${payload.alertValue}`);
        break;

    case "particles":
        IfNotifications.sendRichNotification.setTitle("Fine Particle Count Alert");
        IfNotifications.sendRichNotification.setMessage(`${payload.alertValue}`);
        break;

    default:
        // Skip the notification completely if messageType doesn't match
        IfNotifications.sendRichNotification.skip();
        break;
}