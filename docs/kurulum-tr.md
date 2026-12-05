# Kurulum ve gerçek uçtan uca doğrulama (Render + Twilio + OpenAI/ElevenLabs + ChatGPT)

## 1. Render'a kurulum

1. Depoyu GitHub'a gönderin. Render'da **New → Blueprint** ile depoyu seçin. `render.yaml` iki şey oluşturur: bir web servisi ve bir Postgres veritabanı.
2. Servisin **Environment** bölümüne şu değişkenleri girin:
   - `TWILIO_AUTH_TOKEN`: Twilio Console → Account Info → Auth Token
   - `OPENAI_API_KEY` ve/veya `ELEVENLABS_API_KEY`
   - İsteğe bağlı: `GATEWAY_OUTBOUND_ALLOWED_PREFIXES=+49,+90`. Giden aramaların gidebileceği ön ekleri sınırlar.
3. Otomatik üretilen `GATEWAY_ADMIN_TOKEN` değerini not edin. Bu değer tüm yetkilere sahip yönetici anahtarıdır ve OAuth onay şifresi olarak da kullanılır.
4. Kontrol için `https://<servis>.onrender.com/health` adresini açın. `{"ok": true}` dönmeli.

> Gerçek telefon trafiği için uyku moduna girmeyen bir instance kullanın (blueprint'te `starter`). Ücretsiz instance uyurken gelen çağrıda Twilio webhook'u zaman aşımına uğrar.

## 2. ChatGPT'ye MCP sunucusu olarak ekleme

1. ChatGPT'de Developer mode'u açın ve yeni bir uygulama/bağlayıcı oluşturun.
2. Adres olarak `https://<servis>.onrender.com/mcp` girin, kimlik doğrulama olarak **OAuth** seçin.
3. Açılan onay sayfasında:
   - Yetkileri seçin (`read`, `config`, `calls`).
   - Adınızı yazın. Audit kaydında "Adınız via ChatGPT" olarak görünür.
   - Onay şifresi olarak `GATEWAY_ADMIN_TOKEN` değerini girin.
4. Not: Yazma araçlarının kullanılabilmesi ChatGPT planınıza ve workspace ayarlarınıza bağlı olabilir.

Claude Code, Cursor ve MCP Inspector gibi istemcilerde OAuth yerine bir API anahtarı da kullanabilirsiniz. Anahtar şu komutla oluşturulur:

```bash
curl -X POST https://<servis>.onrender.com/api/v1/api-keys \
  -H "Authorization: Bearer $GATEWAY_ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"name":"claude-code","scopes":["read","config","calls"]}'
```

## 3. ChatGPT'den örnek kullanım

Aşağıdaki istemler sırasıyla verilebilir:

1. "Twilio için bir operatör bağlantısı oluştur: account_sid AC…, auth_token için env:TWILIO_AUTH_TOKEN kullan."
2. "+49 69 … numarasını Frankfurt takma adıyla ekle, Twilio'da doğrula ve webhook'unu gateway'e yönlendir."
3. "A adında openai_realtime sağlayıcısı (env:OPENAI_API_KEY) ve B adında elevenlabs sağlayıcısı (env:ELEVENLABS_API_KEY) oluştur."
4. "Resepsiyon ajanı oluştur, Almanca konuşsun, talimatı şu olsun: …"
5. "Resepsiyon ajanını A ile eşle. B ile de eşle, uzak ajan referansı agent_… olsun."
6. "Frankfurt numarasına gelen çağrıları resepsiyon ajanına yönlendir, konuşma sağlayıcısı olarak B'yi seç ve eşleşmeyi doğrula."
   - Bu istek `set_inbound_route` aracını çağırır.
   - Kural yalnızca geçerliyse kaydedilir. Yanıtta güncel kural ve doğrulama sonucu döner.
7. "Frankfurt numarasından +49 170 … numarasını A sağlayıcısı ve resepsiyon ajanıyla aramak geçerli mi? Arama yapma."
8. "Şimdi bu aramayı başlat, görev: randevuyu teyit et." Ardından: "Çağrının durumu ve sonucu ne?"

## 4. Gerçek uçtan uca doğrulama betiği

`scripts/e2e_real.py` her şeyi yalnızca MCP üzerinden yapar ve şu adımları izler:

1. Yapılandırmayı kurar.
2. Arama yapmadan doğrular.
3. Gelen çağrı kuralını ayarlar.
4. Telefonunuzu gerçekten arar; transkripti ve sonucu yazdırır.
5. Gateway numarasını aramanızı bekler ve gelen çağrının sonucunu gösterir.
6. Son audit kayıtlarını listeler.

```bash
pip install "mcp>=2.3,<3"
export GATEWAY_URL=https://<servis>.onrender.com
export GATEWAY_TOKEN=<GATEWAY_ADMIN_TOKEN veya read,config,calls yetkili API anahtarı>
export TWILIO_ACCOUNT_SID=AC...
export GATEWAY_NUMBER=+49...      # Twilio hesabınızdaki sesli numara
export MY_PHONE=+49...            # test çağrısını alacak telefonunuz
export PROVIDER=openai_realtime   # veya elevenlabs + ELEVENLABS_AGENT_ID=agent_...
python scripts/e2e_real.py
```

ElevenLabs için ek bir ayar gerekir. ElevenLabs panelinde ajanın giriş ve çıkış ses formatı **μ-law 8000 Hz** olmalıdır. Format farklıysa gateway bunu çağrı hatası olarak açıkça raporlar.

## 5. Sorun giderme

- **Doğrulamada `public_url_not_https` görünüyor:** Twilio için `PUBLIC_BASE_URL` https olmalıdır. Render'da bu değer otomatik ayarlanır.
- **`secret_missing` görünüyor:** İlgili ortam değişkeni Render'da tanımlı değil ya da boş.
- **`destination_not_allowed` görünüyor:** Hedef numara `GATEWAY_OUTBOUND_ALLOWED_PREFIXES` listesinin dışında.
- **Gelen çağrıda "number is not available" anonsu duyuluyor:** Numaranın gelen çağrı kuralı yok ya da kural geçersiz. Çağrı `rejected` durumuyla kaydedilir; nedeni `list_calls` ile görebilirsiniz.
