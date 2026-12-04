$base = "http://localhost:8080"

function Assert-Ok($response, $label) {
    if ($response.StatusCode -ge 400) { throw "$label failed: $($response.StatusCode) $($response.Content)" }
    Write-Host "PASS $label"
}

$email = "demo-$([guid]::NewGuid().ToString('N'))@example.com"
$register = Invoke-WebRequest -UseBasicParsing -Method Post -Uri "$base/auth/register" -ContentType "application/json" -Body (@{email=$email;password="DemoPass123!";role="CUSTOMER"} | ConvertTo-Json)
Assert-Ok $register "register"

$login = Invoke-RestMethod -Method Post -Uri "$base/auth/login" -ContentType "application/json" -Body (@{email=$email;password="DemoPass123!"} | ConvertTo-Json)
$headers = @{Authorization="Bearer $($login.access_token)"}

$account = Invoke-RestMethod -Method Post -Uri "$base/accounts" -Headers $headers -ContentType "application/json" -Body '{"type":"SAVINGS"}'
$deposit = Invoke-RestMethod -Method Post -Uri "$base/transactions/deposit" -Headers $headers -ContentType "application/json" -Body (@{account_id=$account.id;amount=1000} | ConvertTo-Json)
$statement = Invoke-RestMethod -Method Get -Uri "$base/accounts/$($account.id)/statement" -Headers $headers

Write-Host "PASS deposit and statement"
Write-Host "Account: $($account.id)"
Write-Host "Balance: $($deposit.balance)"
