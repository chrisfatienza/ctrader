<?php
declare(strict_types=1);

// Copy to /home/YOUR_VIRTUALMIN_USER/private/ctrader-config.php, outside public_html.
// Restrict to the website's PHP-FPM user. Set the same connector key as the Python service.
return [
    'api_key' => '',
    'owner_user_id' => '',  // Exact authenticated owner ID from YOUR existing web application.
];
