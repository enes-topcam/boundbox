# Etiketleme

Fotoğraflara dikdörtgen kutu ya da poligon (segmentasyon) çizip sınıf ve özellik (attribute) atamak için masaüstü etiketleme aracı. PySide6 ile yazıldı.

- Kutu çizme, seçme, silme, geri alma
- Kutu düzeltme: **Shift** basılıyken kenarına / köşesine tıkla, yeni yerine götürüp tekrar tıkla (sürüklemek de olur). Tuşa basmadan: kutuya sağ tık > **Kutuyu düzenle**. Düzenleme tuşu Ayarlar > Genel kısayollar'dan Shift / Ctrl / Alt yapılabilir; tuş basılı değilken kenara tıklamak yeni kutu başlatır
- Sınıflar ve seçmeli özellikler (ör. `corba` → `mercimek / ezogelin / mantar`)
- CVAT for images 1.1 XML içe aktarma
- Segmentasyon: SAM çıktılarını (ve COCO / LabelMe / YOLO-seg / CVAT / maske PNG) içe aktar, yanlış olanları elle düzelt (aşağıda)
- Dışa aktarma: JSON, COCO (segmentation dahil), YOLO (detect / seg), Pascal VOC XML, CVAT XML (polygon dahil), etiketli JPG
- Kesilmiş kutular: her kutu, kenarlarından ayarlanabilir piksel payla kesilir ve seçilen klasörde **yeni bir proje** olarak kaydedilir. Sınıflar aynen kopyalanır, her kesitte asıl kutu aynı sınıf ve seçeneklerle etiketli gelir.
- Açık / koyu tema (sağ üstten seçilir, "Sistem" Windows ayarını takip eder)
- Sesle seçim: "mercimek çorbası" de, corba → mercimek seçilsin; sen sadece kutuyu çiz
- Etikete göre gezinme: sağdaki istatistikte bir seçeneğin (ör. `mercimek`) solundaki oka tıkla, o etiketli fotoğraflar açılsın; birine tıklayınca A / D sadece onlarda gezer (üstteki "… filtresi ×" göstergesiyle biter)
- İstatistik: her sınıf ve seçenek için **etiket** sayısının yanında **fotoğraf** sayısı (bir fotoğrafta 3 mercimek varsa 3 etiket, 1 fotoğraf). Üstteki **İstatistik** düğmesi (Ctrl+I) toplam / etiketli / etiketsiz fotoğraf, toplam etiket ve tüm tabloyu gösterir, CSV olarak kaydedilebilir (Excel'de açılır)
- Sade, iki temalı arayüz: küçük resimli fotoğraf listesi, aktif etiket rozeti (Hazır / … seç), istatistikte her etiketin kısayolu

## Kurulum

### 1. Hazır program (Python gerekmez)

1. [Releases](../../releases) sayfasından en son sürümün `Etiketleme-vX.X-windows.zip` dosyasını indir.
2. Zip'i bir klasöre çıkar.
3. `Etiketleme\Etiketleme.exe` dosyasına çift tıkla.

> Windows "bilinmeyen yayıncı" uyarısı verirse **Ek bilgi → Yine de çalıştır** de.
> `_internal` klasörünü silme ya da exe'yi tek başına başka yere taşıma; ikisi birlikte durmalı.

### 2. Kaynak koddan çalıştırma

Python 3.10 veya üstü gerekir.

```
git clone https://github.com/enes-topcam/boundbox.git
cd boundbox
pip install -r requirements.txt
python main.py
```

Windows'ta `baslat.bat` dosyasına çift tıklayarak da açabilirsin. Noktayla maskeleme aracı için kaynak kod
ortamına `pip install -r requirements-sam.txt` ile model bağımlılıklarını kur. SAM 2.1 ağırlıkları ilk kullanımda indirilebilir.

## Kısayollar

| Tuş | İşlem |
|---|---|
| A / D | Önceki / sonraki fotoğraf veya Tabak sırası açıkken etiket |
| F | Sığdır |
| Fare tekerleği | Yakınlaştırırken imlecin gösterdiği noktayı yumuşakça merkeze yaklaştır |
| Del | Seçili kutuyu sil (soldaki listede fotoğraf seçiliyken: fotoğrafı sil, onay sorar) |
| Ctrl+Del | Fotoğrafı sil |
| Ctrl+Z | Geri al |
| Esc | Çizimi / kenar düzeltmeyi iptal et |
| Shift + tık / sürükle | Kutunun kenarını / köşesini düzelt (tuş ayarlardan değişir) |
| P | Çizim aracı: kutu / poligon |
| B | Fırça aç / kapat ([ ] ya da Ctrl + tekerlek: boyut) |
| T | SAM3 projesinde düzenlenen katman: yemek / tabak |
| K | SAM3 projesinde eksik maskeyi çiz veya kontrolü tamamla |
| X | Seçimi sıfırla |
| Ctrl+E | Dışa aktar |
| Ctrl+I | İstatistik penceresi |
| Ctrl+F | Fotoğraf ara (soldaki arama kutusu; Enter ilk sonucu açar, Esc temizler) |
| Ctrl+Shift+C | Açık fotoğrafın adını kopyala (üstteki ad yanındaki düğme de olur) |
| F5 | Yenile |

Kısayollar program içinden değiştirilebilir.

## Segmentasyon (SAM çıktısını düzeltme)

**İçe aktar → Segmentasyon / SAM çıktısı** ile dosya ya da klasör seç (JSON'u pencereye sürükleyip bırakmak da olur).
Biçim kendiliğinden tanınır:

| Kaynak | Ne verilir |
|---|---|
| COCO JSON | `segmentation` poligon ya da RLE |
| SAM / SAM2 otomatik maske | Fotoğraf başına JSON (`IMG_1.json`, RLE listesi) ya da SA-1B biçimi |
| LabelMe / AnyLabeling / X-AnyLabeling | Fotoğraf başına JSON (`polygon` ve `mask` şekilleri) |
| YOLO-seg | `.txt` klasörü; sınıf adları yakındaki `data.yaml` / `classes.txt`'ten |
| CVAT XML | `polygon` ve `mask` |
| Maske görseli (PNG / BMP / TIF) | `IMG_1.png` (fotoğrafın tüm maskesi, her renk / gri ton ayrı nesne), `IMG_1_0.png`, `IMG_1_mask_3.png` ya da `IMG_1/0.png` (her dosya bir nesne) |

İçe aktarma penceresinde:

- **Etiket eşleme**: dosyadaki her etiket adı (ör. SAM3'e verdiğin metin `lentil soup`) için projedeki sınıf ve
  seçeneği seç (`corba › mercimek`). `corba`, `corba_mercimek`, `mercimek` gibi tanınan adlar kendiliğinden seçilir;
  "(atla)" olanlar alınmaz. Adı olmayan (SAM otomatik) maskeler ve adsız YOLO numaraları (`sınıf 0`) da buradan eşlenir.
- **Güven skoru**: çıktıda skor varsa (SAM3 `score`, YOLO `save_conf`) eşiğin altındakiler atlanır (varsayılan 0.50).
- **Mevcut etiketler**: kutuyla örtüşen maske o etiketin poligonu olur, sınıf ve seçenekler korunur (kutuda seçilmemiş
  seçenek varsa eşlemeden doldurulur). Örtüşmeyenler yeni etiket olarak eklenir.

Elle düzelttiğin poligonların üstüne varsayılan olarak yazılmaz; aynı çıktıyı tekrar içe aktarmak çift kayıt oluşturmaz.

Düzeltme:

- **Noktayla maskele**: etiketi seç, aracı aç ve cismin içine tıkla. SAM 2.1 seçili katman için bir maske önerir.
  Dahil edilecek bölgeye tıkla, çıkarılacak bölgeye **Shift+tık** yap. Sağ tık veya Backspace son ipucunu kaldırır.
  **Enter** önizlemeyi kaydeder, **Esc** iptal eder. Tabak sırasında **K** kaydedilmiş maskeyi onaylar.
- **Nokta taşı**: Shift basılıyken noktayı sürükle (ya da tıkla, götür, tıkla)
- **Nokta ekle**: Shift basılıyken çizginin üstüne tıkla (sürüklersen ekleyip yerleştirir)
- **Nokta sil**: Shift basılıyken noktaya sağ tık
- Tuşa basmadan: poligona sağ tık > **Poligonu düzenle**
- **Bir kısmını yeniden çiz** (sağ tık menüsü): SAM'in kaçırdığı / taşırdığı yerin başında poligonun çizgisine tıkla,
  doğru sınırı tıklayarak çiz, yine çizgiye tıkla. Aradaki kısa bölüm yenisiyle değişir.
- **Parça ekle**, **Poligonu baştan çiz**, **Poligonu kaldır (kutu kalsın)** (sağ tık menüsü). Poligonu olmayan
  kutuya sağ tık > **Poligon çiz**.
- **Yeni poligon**: üstteki "Kutu çiz" düğmesine tıkla ya da **P** → "Poligon çiz". Nesnenin çevresine tıkla
  (basılı tutup sürüklersen serbest çizer); ilk noktaya tıkla, çift tıkla ya da **Enter**: bitir.
  Sağ tık / Backspace son noktayı siler, Esc iptal eder.
- **Fırça** (üstteki araç düğmesi ya da **B**): sürükleyerek boya, Shift basılıyken sürükle: sil.
  Seçili etiketi boyar (sağdaki listeden ya da sağ tık > **Fırçayla düzelt**); seçili yoksa boyamaya başladığın
  yerdeki etikete ekler, boş yerde yeni etiket açar. Esc hedefi bırakır. Boyut: **[ ]** ya da Ctrl + tekerlek.
  Boyanan alan bırakınca poligona çevrilir; yani fırça ve nokta düzenleme aynı etiket üstünde birlikte kullanılabilir.
- **Eliptik düzeltme**: Tabak katmanında fırça açıkken üstteki düğmeye tıkla. Pürüzlü kenarın üzerinden geçip
  fareyi bırakınca fırçanın değdiği bölüm yumuşar. Düğmeye tekrar tıklayarak normal fırçaya dön.
- Soldaki **Poligonu eksik olanlar** filtresi, poligonu olmayan etiketi kalan fotoğrafları gösterir.

### SAM3 projesi (tabak + yemek)

SAM3 betiğinin çıktısı projenin kendi `annotations/*.json` dosyalarıdır; her kutuda iki poligon taşır:

```json
"segmentasyon": {"tabak": [[[x, y], ...]], "yemek": [[[x, y], ...], ...], "kaynak": "sam3",
                 "kontrol_edildi": false, "supheli": ["yemek_bos", "elipse_uymuyor"]}
```

Bu klasörü (fotoğraflar `images/` içinde) **Proje aç** ile açman yeter; biçim olduğu gibi okunup yazılır.

- **Katman**: çizim şeridinden **Yemek** (mavi) veya **Tabak** (turuncu) düğmesini seç. **T** iki katman arasında
  geçiş yapar. Seçili katman dolgulu, diğer katman kesikli çizgiyle görünür. Nokta, bölüm ve fırça düzenlemeleri
  seçili katmana uygulanır. **Kutular** düğmesi kayıtlı kutuları maskelerin üstünde referans olarak gösterir.
  Kutuyu sağ tık > **Kutuyu düzenle** ile ayrıca düzeltebilirsin.
- **Tabak sırası**: fotoğrafta seçili tabağın maskesi ve maskesi eksik tabakların kesikli kutuları görünür.
  Eksik kutuyu sağdaki listeden veya kutu aracıyla fotoğraftan seçebilirsin. **K** bu kutuya poligon çizmeyi
  başlatır. Maskesi hazır olan tabakta **K** etiketi onaylar ve sıradaki bekleyen tabağa geçer.
  **A / D** etiketler arasında gezinir.
  **Buraya kadar onayla**, açık listedeki ilk fotoğraftan seçili etikete kadar tabak maskesi hazır olanları
  topluca onaylar. Maskesi eksik olanlar bekler. **Ctrl+Z** toplu onayı tek seferde geri alır.
  **Tabak yok** ambalaj gibi nesneleri tabak sırasından ve tabak dışa aktarımından çıkarır. Sağdaki listeden
  etiketi yeniden seçerek bu işareti kaldırabilirsin. **Ctrl+Z** son değişikliği geri alır.
  Sol alttaki sayaç, proje genelinde kutusu olan fotoğrafların kaçının tamamlandığını ve kaçının kaldığını gösterir.
  Fotoğraftaki her etiket onaylandığında veya **Tabak yok** olarak işaretlendiğinde fotoğraf tamamlanır.
- **Kontrol**: üstteki durum düğmesi maskesi eksik etiket sayısını, şüphe nedenini veya kontrol durumunu gösterir.
  Eksik maske varsa bu düğme veya **K**, mevcut kutunun eksik katmanında poligon çizmeyi başlatır.
  Maskeler tamamsa **K** fotoğrafı kontrol edildi olarak işaretler ve sonrakine geçer.
- **Filtreler**: "SAM3: şüpheliler" (`supheli` dolu, kontrol edilmemiş), "SAM3: kontrol bekleyenler",
  "SAM3: kontrol edilenler". "Poligonu eksik olanlar" tabağı ya da yemeği boş olanları da gösterir.
- Bu projede yeni çizilen nesneler de aynı biçimde (`kaynak: "elle"`) kaydedilir.
- Dışa aktarmada **SAM3 maskesi**: Yemek, Tabak ya da İkisi (yemek maskeleri yemek sınıflarıyla, tabaklar ayrı
  `tabak` sınıfıyla). YOLO-seg, maskesi eksik olan etiketleri atlayıp sayılarını bildirir.
  YOLO detect, kayıtlı kutu koordinatlarını kullanır. JSON çıktısı her şeyi aynen yazar.

Eğitim için: Dışa aktar → YOLO → **Sınıf + seçenek** (`corba_mercimek` …) ve Görev **Segmentasyon (seg)**,
ya da COCO JSON. Çıkan `yolo/data.yaml` ile `yolo segment train data=.../data.yaml model=yolo11n-seg.pt` doğrudan çalışır.
SAM3 katmanları bulunmayan projelerde poligonu olmayan etiket YOLO-seg'e kutu dikdörtgeni olarak yazılır ve uyarı verilir.

## Sesle seçim

Sağ üstteki mikrofon düğmesi ("Kapalı") mikrofonu açar / kapatır (kısayol **M**). Sınıfı ve seçeneği söylemen yeter:
"mercimek çorbası" → `corba → mercimek`. Sadece "mercimek" demek de olur; aynı ad birden fazla
sınıfta varsa sınıfı da söylemen gerekir.

- **Bas-konuş** (varsayılan): **Space** basılı tutarken konuş, bırakınca seçilir.
- **Sürekli dinle**: tuşa basmadan söylersin. Konuşurken düğme yeşile döner.

Dinleme şeklini ve mikrofonu mikrofon düğmesinin yanındaki oktan ya da Ayarlar → Sesle seçim'den seçebilirsin.
Sonradan taktığın mikrofon listede yoksa **Yenile**'ye bas. Bas-konuş ve aç / kapat tuşlarını Ayarlar → Sesle seçim'den
(ya da Genel kısayollar'dan) istediğin tuşla değiştirebilirsin. Program bir adı iyi anlamıyorsa Ayarlar → Sesle seçim'den ona **sesli ad** ver:
kutuya yaz, **Enter**'a bas; her Enter'da bir ad eklenir (ör. `ezogelin` için "ezo", "ezogelin").
Silmek için adın üstüne tıkla.

Tanıma internetsiz, bilgisayarda yapılır ([Vosk](https://alphacephei.com/vosk/)). İlk açılışta Türkçe model
(~37 MB) bir kere indirilir ve `%LOCALAPPDATA%\Etiketleme\models` klasörüne kaydedilir. İnternetsiz bir
bilgisayarda kullanmak için modeli programın yanına, `models\vosk-model-small-tr-0.3` klasörüne koyabilirsin.

## Exe'yi kendin derlemek

```
pip install pyinstaller
pyinstaller --noconfirm --windowed --name Etiketleme ^
  --hidden-import vosk --hidden-import sounddevice ^
  --collect-binaries vosk --collect-all _sounddevice_data ^
  --exclude-module vosk.transcriber --exclude-module numpy --exclude-module pandas ^
  --exclude-module scipy --exclude-module pyarrow --exclude-module matplotlib main.py
```

Çıktı `dist\Etiketleme\` klasörüne düşer.
