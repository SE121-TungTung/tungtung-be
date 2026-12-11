"""
Idempotent seed script for pronunciation_practice_items:
- 14 IELTS drill topics (6 items each: 4 academic words/collocations + 2 sentences)
- 4 Roadmap levels (6 items each)
Run from tungtung-be:
    .\\venv\\Scripts\\python.exe scripts/seed_pronunciation_practice_items.py
"""

from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.database import SessionLocal
from app.models.pronunciation_practice_item import PronunciationPracticeItem


def _norm(text: str) -> str:
    return " ".join(text.strip().lower().split())


DRILL_SEED: dict[str, list[tuple[str, str, str, str, str]]] = {
    "environment": [
        ("biodiversity", "word", "ˌbaɪ.oʊ.daɪˈvɜːr.sə.ti", "ˌbaɪ.əʊ.daɪˈvɜː.sə.ti", "Nhấn mạnh âm tiết thứ 4 (-ver-), giữ rõ âm /ɜː/."),
        ("sustainability", "word", "səˌsteɪ.nəˈbɪl.ə.ti", "səˌsteɪ.nəˈbɪl.ə.ti", "Trọng âm chính rơi vào -bil-, giảm âm tiết đầu về /ə/."),
        ("deforestation", "word", "ˌdiː.fɔːr.əˈsteɪ.ʃən", "ˌdiː.fɒr.ɪˈsteɪ.ʃən", "Phát âm rõ đuôi /-ʃən/, trọng âm chính ở -sta-."),
        ("carbon footprint", "word", "ˈkɑːr.bən ˈfʊt.prɪnt", "ˈkɑː.bən ˈfʊt.prɪnt", "Âm /ʊ/ ngắn ở foot, bật rõ phụ âm cuối /t/."),
        ("Renewable energy sources significantly reduce greenhouse gas emissions.", "sentence", "rɪˈnuː.ə.bəl ˈen.ər.dʒi ˈsɔːr.sɪz sɪɡˈnɪf.ɪ.kənt.li rɪˈduːs ˈɡriːn.haʊs ɡæs ɪˈmɪʃ.ənz", "rɪˈnjuː.ə.bəl ˈen.ə.dʒi ˈsɔː.sɪz sɪɡˈnɪf.ɪ.kənt.li rɪˈdjuːs ˈɡriːn.haʊs ɡæs ɪˈmɪʃ.ənz", "Nối âm 'reduce greenhouse' mượt và nhấn từ khóa nội dung."),
        ("Stringent environmental regulations protect fragile ecosystems from pollution.", "sentence", "ˈstrɪn.dʒənt ɪnˌvaɪ.rənˈmen.təl ˌreɡ.jəˈleɪ.ʃənz prəˈtekt ˈfrædʒ.aɪl ˈiː.koʊ.sɪs.təmz frəm pəˈluː.ʃən", "ˈstrɪn.dʒənt ɪnˌvaɪ.rənˈmen.təl ˌreɡ.jʊˈleɪ.ʃənz prəˈtekt ˈfrædʒ.aɪl ˈiː.kəʊ.sɪs.təmz frəm pəˈluː.ʃən", "Chú ý cụm phụ âm /str/ đầu câu và âm /dʒ/ trong fragile."),
    ],
    "technology": [
        ("algorithm", "word", "ˈæl.ɡə.rɪ.ðəm", "ˈæl.ɡə.rɪ.ðəm", "Đặt đầu lưỡi giữa hai răng cho âm /ð/ ở âm tiết cuối."),
        ("cybersecurity", "word", "ˌsaɪ.bər.sɪˈkjʊr.ə.ti", "ˌsaɪ.bə.sɪˈkjʊə.rə.ti", "Trọng âm chính vào -cur-, tránh nuốt âm /k/."),
        ("automation", "word", "ˌɔː.təˈmeɪ.ʃən", "ˌɔː.təˈmeɪ.ʃən", "Âm /ɔː/ tròn môi ở đầu từ, trọng âm chính ở -ma-."),
        ("infrastructure", "word", "ˈɪn.frə.strʌk.tʃər", "ˈɪn.frə.strʌk.tʃə", "Trọng âm ở âm tiết đầu tiên, bật rõ âm /tʃ/ cuối."),
        ("Artificial intelligence is transforming modern workplaces at an unprecedented pace.", "sentence", "ˌɑːr.təˈfɪʃ.əl ɪnˈtel.ə.dʒəns ɪz trænsˈfɔːr.mɪŋ ˈmɑː.dərn ˈwɜːrk.pleɪ.sɪz æt ən ʌnˈpres.ə.den.tɪd peɪs", "ˌɑː.tɪˈfɪʃ.əl ɪnˈtel.ɪ.dʒəns ɪz trænsˈfɔː.mɪŋ ˈmɒd.ən ˈwɜːk.pleɪ.sɪz æt ən ʌnˈpres.ɪ.den.tɪd peɪs", "Ngắt nhịp nhẹ sau workplaces và nhấn mạnh unprecedented."),
        ("Cloud computing enables instant collaboration across global teams.", "sentence", "klaʊd kəmˈpjuː.tɪŋ ɪˈneɪ.bəlz ˈɪn.stənt kəˌlæb.əˈreɪ.ʃən əˈkrɔːs ˈɡloʊ.bəl tiːmz", "klaʊd kəmˈpjuː.tɪŋ ɪˈneɪ.bəlz ˈɪn.stənt kəˌlæb.əˈreɪ.ʃən əˈkrɒs ˈɡləʊ.bəl tiːmz", "Giữ rõ nguyên âm đôi /aʊ/ trong cloud và âm /j/ trong computing."),
    ],
    "health": [
        ("cardiovascular", "word", "ˌkɑːr.di.oʊˈvæs.kjə.lər", "ˌkɑː.di.əʊˈvæs.kjʊ.lə", "Trọng âm chính rơi vào âm tiết thứ 4 (-vas-)."),
        ("nutrition", "word", "nuːˈtrɪʃ.ən", "njuːˈtrɪʃ.ən", "Âm /ʃ/ tròn môi rõ, trọng âm vào -tri-."),
        ("sedentary", "word", "ˈsed.ən.ter.i", "ˈsed.ən.tər.i", "Trọng âm ở âm tiết đầu tiên, bật rõ /d/ giữa từ."),
        ("resilience", "word", "rɪˈzɪl.jəns", "rɪˈzɪl.jəns", "Đọc đúng âm /z/ rung nhẹ thay vì /s/."),
        ("Regular physical activity strengthens both mental clarity and immune resilience.", "sentence", "ˈreɡ.jə.lər ˈfɪz.ɪ.kəl ækˈtɪv.ə.ti ˈstreŋ.θənz boʊθ ˈmen.təl ˈkler.ə.ti ænd ɪˈmjuːn rɪˈzɪl.jəns", "ˈreɡ.jʊ.lə ˈfɪz.ɪ.kəl ækˈtɪv.ɪ.ti ˈstreŋ.θənz bəʊθ ˈmen.təl ˈklær.ɪ.ti ænd ɪˈmjuːn rɪˈzɪl.jəns", "Chú ý cụm /ŋθ/ trong strengthens và /θ/ trong both."),
        ("Preventive healthcare reduces long-term pressure on public hospitals.", "sentence", "prɪˈven.tɪv ˈhelθ.ker rɪˈduː.sɪz ˈlɔːŋ.tɜːrm ˈpreʃ.ər ɑːn ˈpʌb.lɪk ˈhɑː.spɪ.təlz", "prɪˈven.tɪv ˈhelθ.keə rɪˈdjuː.sɪz ˈlɒŋ.tɜːm ˈpreʃ.ə ɒn ˈpʌb.lɪk ˈhɒs.pɪ.təlz", "Phát âm rõ âm /θ/ cuối health trước khi chuyển sang care."),
    ],
    "education": [
        ("pedagogy", "word", "ˈped.ə.ɡɑː.dʒi", "ˈped.ə.ɡɒdʒ.i", "Trọng âm đầu, kết thúc bằng âm /dʒi/ nhẹ nhàng."),
        ("curriculum", "word", "kəˈrɪk.jə.ləm", "kəˈrɪk.jʊ.ləm", "Nhấn vào -ric-, tránh đọc thành âm /u/ nặng ở đầu."),
        ("literacy", "word", "ˈlɪt̬.ər.ə.si", "ˈlɪt.ər.ə.si", "Trọng âm âm tiết 1, âm /s/ rõ ở âm tiết cuối."),
        ("meritocracy", "word", "ˌmer.əˈtɑː.krə.si", "ˌmer.ɪˈtɒk.rə.si", "Trọng âm chính vào -to-, âm ngắn gọn dứt khoát."),
        ("Interactive teaching methods encourage students to think critically and independently.", "sentence", "ˌɪn.t̬ərˈæk.tɪv ˈtiː.tʃɪŋ ˈmeθ.ədz ɪnˈkɜːr.ɪdʒ ˈstuː.dənts tuː θɪŋk ˈkrɪt̬.ɪ.kli ænd ˌɪn.dɪˈpen.dənt.li", "ˌɪn.tərˈæk.tɪv ˈtiː.tʃɪŋ ˈmeθ.ədz ɪnˈkʌr.ɪdʒ ˈstjuː.dənts tuː θɪŋk ˈkrɪt.ɪ.kəl.i ænd ˌɪn.dɪˈpen.dənt.li", "Luyện hai âm /θ/ liên tiếp trong methods và think."),
        ("Equal access to quality education bridges socioeconomic gaps.", "sentence", "ˈiː.kwəl ˈæk.ses tuː ˈkwɑː.lə.ti ˌedʒ.əˈkeɪ.ʃən ˈbrɪdʒ.ɪz ˌsoʊ.si.oʊˌek.əˈnɑː.mɪk ɡæps", "ˈiː.kwəl ˈæk.ses tuː ˈkwɒl.ə.ti ˌedʒ.ʊˈkeɪ.ʃən ˈbrɪdʒ.ɪz ˌsəʊ.si.əʊˌiː.kəˈnɒm.ɪk ɡæps", "Chú ý đuôi /-ɪz/ trong bridges và âm /dʒ/ ở education."),
    ],
    "travel": [
        ("itinerary", "word", "aɪˈtɪn.ə.rer.i", "aɪˈtɪn.ər.ər.i", "Mở đầu bằng /aɪ/, trọng âm chính rơi vào âm tiết thứ 2 (-tin-)."),
        ("hospitality", "word", "ˌhɑː.spɪˈtæl.ə.ti", "ˌhɒs.pɪˈtæl.ə.ti", "Trọng âm chính ở -tal-, bật hơi nhẹ âm /h/."),
        ("picturesque", "word", "ˌpɪk.tʃəˈresk", "ˌpɪk.tʃəˈresk", "Trọng âm rơi vào âm tiết cuối -resque, bật rõ /sk/."),
        ("destination", "word", "ˌdes.təˈneɪ.ʃən", "ˌdes.tɪˈneɪ.ʃən", "Phát âm rõ cụm /st/ ở giữa từ."),
        ("Exploring historic landmarks offers a deeper appreciation of local heritage.", "sentence", "ɪkˈsplɔːr.ɪŋ hɪˈstɔːr.ɪk ˈlænd.mɑːrks ˈɔː.fərz ə ˈdiː.pər əˌpriː.ʃiˈeɪ.ʃən əv ˈloʊ.kəl ˈher.ɪ.tɪdʒ", "ɪkˈsplɔː.rɪŋ hɪˈstɒr.ɪk ˈlænd.mɑːks ˈɒf.əz ə ˈdiː.pər əˌpriː.ʃiˈeɪ.ʃən əv ˈləʊ.kəl ˈher.ɪ.tɪdʒ", "Nối âm 'offers a' và giữ ngữ điệu xuống cuối câu."),
        ("Responsible tourism safeguards fragile natural habitats.", "sentence", "rɪˈspɑːn.sə.bəl ˈtʊr.ɪ.zəm ˈseɪf.ɡɑːrdz ˈfrædʒ.aɪl ˈnætʃ.ər.əl ˈhæb.ə.tæts", "rɪˈspɒn.sə.bəl ˈtʊə.rɪ.zəm ˈseɪf.ɡɑːdz ˈfrædʒ.aɪl ˈnætʃ.ər.əl ˈhæb.ɪ.tæts", "Phát âm rõ âm /z/ cuối safeguards và habitats."),
    ],
    "culture": [
        ("multicultural", "word", "ˌmʌl.t̬iˈkʌl.tʃər.əl", "ˌmʌl.tiˈkʌl.tʃər.əl", "Giữ nguyên âm ngắn /ʌ/ ở cả mul- và cul-, nhấn -cul-."),
        ("assimilation", "word", "əˌsɪm.əˈleɪ.ʃən", "əˌsɪm.ɪˈleɪ.ʃən", "Trọng âm chính vào -la-, âm đầu lướt nhẹ về /ə/."),
        ("authentic", "word", "ɔːˈθen.tɪk", "ɔːˈθen.tɪk", "Đặt đầu lưỡi giữa hai răng cho âm /θ/ trước -en-."),
        ("preservation", "word", "ˌprez.ərˈveɪ.ʃən", "ˌprez.əˈveɪ.ʃən", "Âm /z/ rung nhẹ ở pre-s-er-va-tion, nhấn -va-."),
        ("Traditional festivals keep ancestral customs alive across younger generations.", "sentence", "trəˈdɪʃ.ən.əl ˈfes.tə.vəlz kiːp ænˈses.trəl ˈkʌs.təmz əˈlaɪv əˈkrɔːs ˈjʌŋ.ɡər ˌdʒen.əˈreɪ.ʃənz", "trəˈdɪʃ.ən.əl ˈfes.tɪ.vəlz kiːp ænˈses.trəl ˈkʌs.təmz əˈlaɪv əˈkrɒs ˈjʌŋ.ɡə ˌdʒen.əˈreɪ.ʃənz", "Chú ý nối âm 'keep ancestral' và nhấn vào generations."),
        ("Linguistic diversity reflects centuries of rich human history.", "sentence", "lɪŋˈɡwɪs.tɪk daɪˈvɜːr.sə.ti rɪˈflekts ˈsen.tʃər.iz əv rɪtʃ ˈhjuː.mən ˈhɪs.tər.i", "lɪŋˈɡwɪs.tɪk daɪˈvɜː.sɪ.ti rɪˈflekts ˈsen.tʃər.iz əv rɪtʃ ˈhjuː.mən ˈhɪs.tər.i", "Giữ âm mũi /ŋ/ trước /gw/ trong linguistic."),
    ],
    "work": [
        ("entrepreneurship", "word", "ˌɑːn.trə.prəˈnɜːr.ʃɪp", "ˌɒn.trə.prəˈnɜː.ʃɪp", "Trọng âm chính rơi vào -neur- với âm /ɜː/ tròn môi."),
        ("productivity", "word", "ˌprɑː.dʌkˈtɪv.ə.ti", "ˌprɒd.ʌkˈtɪv.ə.ti", "Nhấn vào -tiv-, phát âm ngắn dứt khoát âm /ɪ/."),
        ("burnout", "word", "ˈbɜːrn.aʊt", "ˈbɜːn.aʊt", "Ghép mượt giữa /ɜː/ và nguyên âm đôi /aʊ/."),
        ("remuneration", "word", "rɪˌmjuː.nəˈreɪ.ʃən", "rɪˌmjuː.nəˈreɪ.ʃən", "Nhấn chính vào -ra-, lưu ý âm /mj/ ở âm tiết thứ 2."),
        ("Flexible working hours improve employee retention and job satisfaction.", "sentence", "ˈflek.sə.bəl ˈwɜːr.kɪŋ ˈaʊ.ərz ɪmˈpruːv ɪmˈplɔɪ.iː rɪˈten.ʃən ænd dʒɑːb ˌsæt̬.ɪsˈfæk.ʃən", "ˈflek.sə.bəl ˈwɜː.kɪŋ ˈaʊ.əz ɪmˈpruːv ˌem.plɔɪˈiː rɪˈten.ʃən ænd dʒɒb ˌsæt.ɪsˈfæk.ʃən", "Chữ h trong hours là âm câm, bắt đầu bằng /aʊ/."),
        ("Continuous upskilling is essential in an evolving labor market.", "sentence", "kənˈtɪn.ju.əs ˈʌp.skɪl.ɪŋ ɪz ɪˈsen.ʃəl ɪn ən ɪˈvɑːl.vɪŋ ˈleɪ.bər ˈmɑːr.kɪt", "kənˈtɪn.ju.əs ˈʌp.skɪl.ɪŋ ɪz ɪˈsen.ʃəl ɪn ən ɪˈvɒl.vɪŋ ˈleɪ.bə ˈmɑː.kɪt", "Nối âm 'is essential in an evolving' thật tự nhiên."),
    ],
    "media": [
        ("journalism", "word", "ˈdʒɜːr.nə.lɪ.zəm", "ˈdʒɜː.nəl.ɪ.zəm", "Bật âm /dʒ/ đầu từ, kéo nhẹ /ɜː/, nhấn âm tiết đầu."),
        ("propaganda", "word", "ˌprɑː.pəˈɡæn.də", "ˌprɒp.əˈɡæn.də", "Trọng âm rơi vào -gan- với âm /æ/ mở miệng rộng."),
        ("censorship", "word", "ˈsen.sər.ʃɪp", "ˈsen.sə.ʃɪp", "Phân biệt rõ /s/ ở cen- và /ʃ/ ở -ship."),
        ("misinformation", "word", "ˌmɪs.ɪn.fərˈmeɪ.ʃən", "ˌmɪs.ɪn.fəˈmeɪ.ʃən", "Trọng âm chính vào -ma-, rõ đuôi /-ʃən/."),
        ("Digital platforms shape public opinion far faster than traditional print.", "sentence", "ˈdɪdʒ.ə.təl ˈplæt.fɔːrmz ʃeɪp ˈpʌb.lɪk əˈpɪn.jən fɑːr ˈfæs.tər ðæn trəˈdɪʃ.ən.əl prɪnt", "ˈdɪdʒ.ɪ.təl ˈplæt.fɔːmz ʃeɪp ˈpʌb.lɪk əˈpɪn.jən fɑː ˈfɑː.stə ðæn trəˈdɪʃ.ən.əl prɪnt", "Phân biệt /ʃ/ trong shape và /ð/ trong than."),
        ("Critical media literacy helps citizens verify unreliable news sources.", "sentence", "ˈkrɪt̬.ɪ.kəl ˈmiː.di.ə ˈlɪt̬.ər.ə.si helps ˈsɪt̬.ɪ.zənz ˈver.ə.faɪ ˌʌn.rɪˈlaɪ.ə.bəl nuːz ˈsɔːr.sɪz", "ˈkrɪt.ɪ.kəl ˈmiː.di.ə ˈlɪt.ər.ə.si helps ˈsɪt.ɪ.zənz ˈver.ɪ.faɪ ˌʌn.rɪˈlaɪ.ə.bəl njuːz ˈsɔː.sɪz", "Chú ý bật âm /v/ ở verify và /z/ ở sources."),
    ],
    "crime": [
        ("rehabilitation", "word", "ˌriː.həˌbɪl.əˈteɪ.ʃən", "ˌriː.əˌbɪl.ɪˈteɪ.ʃən", "Nhấn chính vào -ta-, giữ nguyên nhịp 6 âm tiết mượt."),
        ("legislation", "word", "ˌledʒ.əˈsleɪ.ʃən", "ˌledʒ.ɪˈsleɪ.ʃən", "Âm /dʒ/ ở le-gis-, trọng âm chính rơi vào -la-."),
        ("deterrent", "word", "dɪˈtɜːr.ənt", "dɪˈter.ənt", "Nhấn vào âm tiết 2 (-ter-), tránh nuốt âm /t/ cuối."),
        ("surveillance", "word", "sɜːrˈveɪ.ləns", "sɜːˈveɪ.ləns", "Nhấn âm tiết 2 (-veil-), đọc rõ âm /v/ rung nhẹ."),
        ("Community service programs often reduce reoffending rates among young offenders.", "sentence", "kəˈmjuː.nə.ti ˈsɜːr.vɪs ˈproʊ.ɡræmz ˈɔːf.ən rɪˈduːs ˌriː.əˈfen.dɪŋ reɪts əˈmʌŋ jʌŋ əˈfen.dərz", "kəˈmjuː.nɪ.ti ˈsɜː.vɪs ˈprəʊ.ɡræmz ˈɒf.ən rɪˈdjuːs ˌriː.əˈfen.dɪŋ reɪts əˈmʌŋ jʌŋ əˈfen.dəz", "Lướt nhẹ chữ t trong often, nhấn rõ community service."),
        ("Fair judicial systems uphold transparency and social justice.", "sentence", "fer dʒuːˈdɪʃ.əl ˈsɪs.təmz ʌpˈhoʊld trænsˈper.ən.si ænd ˈsoʊ.ʃəl ˈdʒʌs.tɪs", "feə dʒuːˈdɪʃ.əl ˈsɪs.təmz ʌpˈhəʊld trænsˈpær.ən.si ænd ˈsəʊ.ʃəl ˈdʒʌs.tɪs", "Phân biệt rõ /ʃ/ ở judicial, social và /dʒ/ ở justice."),
    ],
    "urbanization": [
        ("metropolitan", "word", "ˌmet.rəˈpɑː.lɪ.tən", "ˌmet.rəˈpɒl.ɪ.tən", "Trọng âm chính vào -po-, âm ngắn dứt khoát."),
        ("congestion", "word", "kənˈdʒes.tʃən", "kənˈdʒes.tʃən", "Chú ý hai âm tắc xát /dʒ/ và /tʃ/ liên tiếp."),
        ("gentrification", "word", "ˌdʒen.trə.fəˈkeɪ.ʃən", "ˌdʒen.trɪ.fɪˈkeɪ.ʃən", "Bật âm /dʒ/ đầu từ, nhấn chính vào -ca-."),
        ("affordable", "word", "əˈfɔːr.də.bəl", "əˈfɔː.də.bəl", "Âm đầu lướt /ə/, trọng âm ở -for-."),
        ("Expanding public transit networks significantly alleviates urban traffic congestion.", "sentence", "ɪkˈspæn.dɪŋ ˈpʌb.lɪk ˈtræn.zɪt ˈnet.wɜːrks sɪɡˈnɪf.ɪ.kənt.li əˈliː.vi.eɪts ˈɜːr.bən ˈtræf.ɪk kənˈdʒes.tʃən", "ɪkˈspæn.dɪŋ ˈpʌb.lɪk ˈtræn.zɪt ˈnet.wɜːks sɪɡˈnɪf.ɪ.kənt.li əˈliː.vi.eɪts ˈɜː.bən ˈtræf.ɪk kənˈdʒes.tʃən", "Giữ rõ nguyên âm /iː/ đôi trong alleviates."),
        ("High-density housing demands careful green space planning.", "sentence", "ˌhaɪˈden.sə.ti ˈhaʊ.zɪŋ dɪˈmændz ˈker.fəl ɡriːn speɪs ˈplæn.ɪŋ", "ˌhaɪˈden.sɪ.ti ˈhaʊ.zɪŋ dɪˈmɑːndz ˈkeə.fəl ɡriːn speɪs ˈplæn.ɪŋ", "Âm s ở giữa housing đọc rung thành /z/."),
    ],
    "economy": [
        ("inflation", "word", "ɪnˈfleɪ.ʃən", "ɪnˈfleɪ.ʃən", "Trọng âm chính rơi vào -fla- với âm đôi /eɪ/."),
        ("recession", "word", "rɪˈseʃ.ən", "rɪˈseʃ.ən", "Nhấn vào -ces-, bật rõ âm /ʃ/ giữa từ."),
        ("subsidy", "word", "ˈsʌb.sə.di", "ˈsʌb.sɪ.di", "Trọng âm âm tiết đầu, nguyên âm ngắn /ʌ/."),
        ("fiscal policy", "word", "ˈfɪs.kəl ˈpɑː.lə.si", "ˈfɪs.kəl ˈpɒl.ɪ.si", "Giữ rõ cụm /sk/ trong fiscal và nhấn âm đầu policy."),
        ("Rising inflation undermines household purchasing power across emerging economies.", "sentence", "ˈraɪ.zɪŋ ɪnˈfleɪ.ʃən ˌʌn.dərˈmaɪnz ˈhaʊs.hoʊld ˈpɜːr.tʃəs.ɪŋ ˈpaʊ.ər əˈkrɔːs ɪˈmɜːr.dʒɪŋ ɪˈkɑː.nə.miz", "ˈraɪ.zɪŋ ɪnˈfleɪ.ʃən ˌʌn.dəˈmaɪnz ˈhaʊs.həʊld ˈpɜː.tʃəs.ɪŋ ˈpaʊ.ər əˈkrɒs ɪˈmɜː.dʒɪŋ ɪˈkɒn.ə.miz", "Luyện rõ /tʃ/ ở purchasing và /dʒ/ ở emerging."),
        ("Targeted government subsidies stimulate small business recovery.", "sentence", "ˈtɑːr.ɡɪt.ɪd ˈɡʌv.ərn.mənt ˈsʌb.sə.diz ˈstɪm.jə.leɪt smɔːl ˈbɪz.nəs rɪˈkʌv.ər.i", "ˈtɑː.ɡɪt.ɪd ˈɡʌv.ən.mənt ˈsʌb.sɪ.diz ˈstɪm.jʊ.leɪt smɔːl ˈbɪz.nɪs rɪˈkʌv.ər.i", "Chú ý business chỉ có 2 âm tiết: /ˈbɪz.nəs/."),
    ],
    "science": [
        ("hypothesis", "word", "haɪˈpɑː.θə.sɪs", "haɪˈpɒθ.ə.sɪs", "Bật âm /θ/ rõ ở âm tiết thứ 3, nhấn âm tiết 2."),
        ("empirical", "word", "ɪmˈpɪr.ɪ.kəl", "ɪmˈpɪr.ɪ.kəl", "Trọng âm rơi vào -pir-, tránh kéo dài âm /ɪ/."),
        ("breakthrough", "word", "ˈbreɪk.θruː", "ˈbreɪk.θruː", "Đưa lưỡi giữa hai răng cho /θr/ ngay sau phụ âm /k/."),
        ("phenomenon", "word", "fəˈnɑː.mə.nɑːn", "fəˈnɒm.ɪ.nən", "Phát âm đầu từ bằng /f/, trọng âm vào âm tiết 2."),
        ("Rigorous peer review ensures that published experiments remain reproducible.", "sentence", "ˈrɪɡ.ər.əs pɪr rɪˈvjuː ɪnˈʃʊrz ðæt ˈpʌb.lɪʃt ɪkˈsper.ə.mənts rɪˈmeɪn ˌriː.prəˈduː.sə.bəl", "ˈrɪɡ.ər.əs pɪə rɪˈvjuː ɪnˈʃʊəz ðæt ˈpʌb.lɪʃt ɪkˈsper.ɪ.mənts rɪˈmeɪn ˌriː.prəˈdjuː.sə.bəl", "Đuôi -ed trong published đọc là /t/ vô thanh."),
        ("Space exploration inspires breakthroughs in everyday medical imaging.", "sentence", "speɪs ˌek.spləˈreɪ.ʃən ɪnˈspaɪrz ˈbreɪk.θruːz ɪn ˈev.ri.deɪ ˈmed.ɪ.kəl ˈɪm.ɪ.dʒɪŋ", "speɪs ˌek.spləˈreɪ.ʃən ɪnˈspaɪəz ˈbreɪk.θruːz ɪn ˈev.ri.deɪ ˈmed.ɪ.kəl ˈɪm.ɪ.dʒɪŋ", "Giữ rõ nguyên âm đôi /aɪ/ trong inspires."),
    ],
    "family": [
        ("generation gap", "word", "ˌdʒen.əˈreɪ.ʃən ɡæp", "ˌdʒen.əˈreɪ.ʃən ɡæp", "Bật rõ /dʒ/ đầu từ và /p/ đóng ở cuối gap."),
        ("upbringing", "word", "ˈʌpˌbrɪŋ.ɪŋ", "ˈʌpˌbrɪŋ.ɪŋ", "Trọng âm đầu tiên, lưu ý âm mũi /ŋ/ ở cả 2 âm cuối."),
        ("solidarity", "word", "ˌsɑː.ləˈder.ə.ti", "ˌsɒl.ɪˈdær.ə.ti", "Trọng âm chính vào -dar-, phân biệt US/UK nhẹ nhàng."),
        ("demographics", "word", "ˌdem.əˈɡræf.ɪks", "ˌdem.əˈɡræf.ɪks", "Nhấn chính vào -gra-, giữ nguyên phụ âm cuối /ks/."),
        ("Intergenerational households foster emotional support and mutual respect.", "sentence", "ˌɪn.t̬ər.dʒen.əˈreɪ.ʃən.əl ˈhaʊs.hoʊldz ˈfɑː.stər ɪˈmoʊ.ʃən.əl səˈpɔːrt ænd ˈmjuː.tʃu.əl rɪˈspekt", "ˌɪn.tə.dʒen.əˈreɪ.ʃən.əl ˈhaʊs.həʊldz ˈfɒs.tər ɪˈməʊ.ʃən.əl səˈpɔːt ænd ˈmjuː.tʃu.əl rɪˈspekt", "Phát âm mutual với âm /tʃ/ rõ ở giữa."),
        ("Parental guidance strongly shapes a child's long-term confidence.", "sentence", "pəˈren.təl ˈɡaɪ.dəns ˈstrɔːŋ.li ʃeɪps ə tʃaɪldz ˈlɔːŋ.tɜːrm ˈkɑːn.fə.dəns", "pəˈren.təl ˈɡaɪ.dəns ˈstrɒŋ.li ʃeɪps ə tʃaɪldz ˈlɒŋ.tɜːm ˈkɒn.fɪ.dəns", "Chú ý trọng âm parental rơi vào -ren-, không phải âm đầu."),
    ],
    "food": [
        ("cuisine", "word", "kwɪˈziːn", "kwɪˈziːn", "Trọng âm âm tiết 2, kết hợp âm /kw/ và /z/."),
        ("agricultural", "word", "ˌæɡ.rəˈkʌl.tʃər.əl", "ˌæɡ.rɪˈkʌl.tʃər.əl", "Trọng âm chính vào -cul-, rõ âm /tʃ/ trước đuôi -al."),
        ("preservative", "word", "prɪˈzɜːr.və.tɪv", "prɪˈzɜː.və.tɪv", "Nhấn vào -ser-, chú ý âm /z/ rung nhẹ."),
        ("processed food", "word", "ˈprɑː.sest fuːd", "ˈprəʊ.sest fuːd", "Đuôi -ed của processed đọc là /t/ vô thanh."),
        ("Locally sourced organic produce retains fresher flavor and vital nutrients.", "sentence", "ˈloʊ.kəl.i sɔːrst ɔːrˈɡæn.ɪk ˈprɑː.duːs rɪˈteɪnz ˈfreʃ.ər ˈfleɪ.vər ænd ˈvaɪ.təl ˈnuː.tri.ənts", "ˈləʊ.kəl.i sɔːst ɔːˈɡæn.ɪk ˈprɒd.juːs rɪˈteɪnz ˈfreʃ.ə ˈfleɪ.vər ænd ˈvaɪ.təl ˈnjuː.tri.ənts", "Lưu ý danh từ produce nhấn âm tiết 1."),
        ("Culinary traditions unite families around shared cultural values.", "sentence", "ˈkʌl.ə.ner.i trəˈdɪʃ.ənz juːˈnaɪt ˈfæm.əl.iz əˈraʊnd ʃerd ˈkʌl.tʃər.əl ˈvæl.juːz", "ˈkʌl.ɪ.nər.i trəˈdɪʃ.ənz juːˈnaɪt ˈfæm.əl.iz əˈraʊnd ʃeəd ˈkʌl.tʃər.əl ˈvæl.juːz", "Bắt đầu culinary bằng /kʌl/ thay vì /kjuː/."),
    ],
}


ROADMAP_SEED: dict[str, list[tuple[str, str, str, str, str]]] = {
    "level:1": [
        ("sheep", "word", "ʃiːp", "ʃiːp", "Cười nhẹ và kéo dài nguyên âm /iː/ để phân biệt với ship."),
        ("ship", "word", "ʃɪp", "ʃɪp", "Phát âm ngắn gọn /ɪ/, không kéo dài như /iː/."),
        ("three", "word", "θriː", "θriː", "Đặt đầu lưỡi giữa hai răng cho âm /θ/ rồi trượt sang /r/."),
        ("tree", "word", "triː", "triː", "Bật âm /t/ từ lợi răng trên, khác hẳn âm xát /θ/."),
        ("right", "word", "raɪt", "raɪt", "Uốn nhẹ đầu lưỡi không chạm vòm miệng cho âm /r/."),
        ("light", "word", "laɪt", "laɪt", "Chạm đầu lưỡi vào lợi răng trên trước khi hạ xuống cho /l/."),
    ],
    "level:2": [
        ("comfortable", "word", "ˈkʌm.fər.tə.bəl", "ˈkʌm.fə.tə.bəl", "Chỉ đọc 3–4 âm tiết (/ˈkʌmf.tə.bəl/), nhấn âm đầu tiên."),
        ("psychology", "word", "saɪˈkɑː.lə.dʒi", "saɪˈkɒl.ə.dʒi", "Chữ p đầu tiên là âm câm, trọng âm rơi vào -cho-."),
        ("photographer", "word", "fəˈtɑː.ɡrə.fər", "fəˈtɒɡ.rə.fə", "Trọng âm chuyển sang âm tiết 2 (-to-), âm đầu thành /ə/."),
        ("vegetable", "word", "ˈvedʒ.tə.bəl", "ˈvedʒ.tə.bəl", "Chỉ có 3 âm tiết: /ˈvedʒ.tə.bəl/, không đọc 4 âm tiết."),
        ("entrepreneur", "word", "ˌɑːn.trə.prəˈnɜːr", "ˌɒn.trə.prəˈnɜː", "Trọng âm chính nằm ở âm tiết cuối -neur."),
        ("island", "word", "ˈaɪ.lənd", "ˈaɪ.lənd", "Chữ s là âm câm hoàn toàn, bắt đầu bằng /aɪ/."),
    ],
    "level:3": [
        ("Turn off the lights when you leave.", "sentence", "tɜːrn ɔːf ðə laɪts wen juː liːv", "tɜːn ɒf ðə laɪts wen juː liːv", "Nối âm 'turn off' thành /tɜːr.nɔːf/ và đọc nhẹ từ 'the'."),
        ("I have a lot of work to finish today.", "sentence", "aɪ hæv ə lɑːt əv wɜːrk tə ˈfɪn.ɪʃ təˈdeɪ", "aɪ hæv ə lɒt əv wɜːk tə ˈfɪn.ɪʃ təˈdeɪ", "Lướt yếu 'have a lot of' để giữ nhịp điệu tự nhiên."),
        ("Can I get a cup of coffee, please?", "sentence", "kæn aɪ ɡet ə kʌp əv ˈkɔː.fi pliːz", "kæn aɪ ɡet ə kʌp əv ˈkɒf.i pliːz", "Nối âm 'get a' và 'cup of', lên giọng nhẹ cuối câu hỏi."),
        ("Pick it up before it falls down.", "sentence", "pɪk ɪt ʌp bɪˈfɔːr ɪt fɔːlz daʊn", "pɪk ɪt ʌp bɪˈfɔːr ɪt fɔːlz daʊn", "Nối liên tục cụm 'pick it up' thành 1 nhịp liền mạch."),
        ("She asked for an extra sheet of paper.", "sentence", "ʃiː æskt fɔːr ən ˈek.strə ʃiːt əv ˈpeɪ.pər", "ʃiː ɑːskt fɔːr ən ˈek.strə ʃiːt əv ˈpeɪ.pə", "Bật cụm phụ âm /skt/ ở asked rồi nối 'for an'."),
        ("They decided to move out next month.", "sentence", "ðeɪ dɪˈsaɪ.dɪd tə muːv aʊt nekst mʌnθ", "ðeɪ dɪˈsaɪ.dɪd tə muːv aʊt nekst mʌnθ", "Nối âm 'move out' và giữ âm /θ/ cuối month."),
    ],
    "level:4": [
        ("Although public transport is affordable, many commuters still prefer private cars.", "sentence", "ɔːlˈðoʊ ˈpʌb.lɪk ˈtræn.spɔːrt ɪz əˈfɔːr.də.bəl ˈmen.i kəˈmjuː.t̬ərz stɪl prɪˈfɜːr ˈpraɪ.vət kɑːrz", "ɔːlˈðəʊ ˈpʌb.lɪk ˈtræn.spɔːt ɪz əˈfɔː.də.bəl ˈmen.i kəˈmjuː.təz stɪl prɪˈfɜː ˈpraɪ.vət kɑːz", "Nghỉ nhẹ sau dấu phẩy, nhấn tương phản vào public và private."),
        ("In my perspective, governments should invest heavily in preventive healthcare.", "sentence", "ɪn maɪ pərˈspek.tɪv ˈɡʌv.ərn.mənts ʃʊd ɪnˈvest ˈhev.ə.li ɪn prɪˈven.tɪv ˈhelθ.ker", "ɪn maɪ pəˈspek.tɪv ˈɡʌv.ən.mənts ʃʊd ɪnˈvest ˈhev.ɪ.li ɪn prɪˈven.tɪv ˈhelθ.keə", "Tạo nhịp tự nhiên ở 'In my perspective,' rồi nhấn vào invest heavily."),
        ("Over the past decade, remote work has transformed how teams collaborate.", "sentence", "ˈoʊ.vər ðə pæst ˈdek.eɪd rɪˈmoʊt wɜːrk hæz trænsˈfɔːrmd haʊ tiːmz kəˈlæb.ə.reɪt", "ˈəʊ.və ðə pɑːst ˈdek.eɪd rɪˈməʊt wɜːk hæz trænsˈfɔːmd haʊ tiːmz kəˈlæb.ə.reɪt", "Nhấn rõ cụm danh từ 'remote work' và động từ 'transformed'."),
        ("What concerns experts most is the rapid loss of biodiversity.", "sentence", "wʌt kənˈsɜːrnz ˈek.spɜːrts moʊst ɪz ðə ˈræp.ɪd lɔːs əv ˌbaɪ.oʊ.daɪˈvɜːr.sə.ti", "wʌt kənˈsɜːnz ˈek.spɜːts məʊst ɪz ðə ˈræp.ɪd lɒs əv ˌbaɪ.əʊ.daɪˈvɜː.sɪ.ti", "Dùng câu chẻ nhấn mạnh cụm 'most' và ngắt hơi nhẹ trước 'is'."),
        ("Balancing economic growth with environmental protection remains a global challenge.", "sentence", "ˈbæl.ən.sɪŋ ˌek.əˈnɑː.mɪk ɡroʊθ wɪð ɪnˌvaɪ.rənˈmen.təl prəˈtek.ʃən rɪˈmeɪnz ə ˈɡloʊ.bəl ˈtʃæl.ɪndʒ", "ˈbæl.ən.sɪŋ ˌiː.kəˈnɒm.ɪk ɡrəʊθ wɪð ɪnˌvaɪ.rənˈmen.təl prəˈtek.ʃən rɪˈmeɪnz ə ˈɡləʊ.bəl ˈtʃæl.ɪndʒ", "Phát âm rõ cặp /θ/ và /ð/ liên tiếp trong 'growth with'."),
        ("Practical experience is often just as valuable as formal academic qualifications.", "sentence", "ˈpræk.tɪ.kəl ɪkˈspɪr.i.əns ɪz ˈɔːf.ən dʒʌst æz ˈvæl.jə.bəl æz ˈfɔːr.məl ˌæk.əˈdem.ɪk ˌkwɑː.lə.fəˈkeɪ.ʃənz", "ˈpræk.tɪ.kəl ɪkˈspɪə.ri.əns ɪz ˈɒf.ən dʒʌst æz ˈvæl.jʊ.bəl æz ˈfɔː.məl ˌæk.əˈdem.ɪk ˌkwɒl.ɪ.fɪˈkeɪ.ʃənz", "Giữ nhịp rõ ràng, nhấn đều ở practical experience và academic qualifications."),
    ],
}


def seed_pronunciation_items() -> None:
    db = SessionLocal()
    try:
        existing_rows = (
            db.query(
                PronunciationPracticeItem.kind,
                PronunciationPracticeItem.context_key,
                PronunciationPracticeItem.text_key,
            )
            .filter(PronunciationPracticeItem.deleted_at.is_(None))
            .all()
        )
        seen = {(r[0], r[1], r[2]) for r in existing_rows}

        inserted = 0

        for topic_key, items in DRILL_SEED.items():
            ctx = f"topic:{topic_key}"
            for text_val, target_type, ipa_us, ipa_uk, hint in items:
                tk = _norm(text_val)
                if ("drill", ctx, tk) in seen:
                    continue
                seen.add(("drill", ctx, tk))
                db.add(
                    PronunciationPracticeItem(
                        kind="drill",
                        context_key=ctx,
                        text=text_val,
                        text_key=tk,
                        target_type=target_type,
                        ipa_us=ipa_us,
                        ipa_uk=ipa_uk,
                        hint=hint,
                        usage_count=0,
                    )
                )
                inserted += 1

        for ctx, items in ROADMAP_SEED.items():
            for text_val, target_type, ipa_us, ipa_uk, hint in items:
                tk = _norm(text_val)
                if ("roadmap", ctx, tk) in seen:
                    continue
                seen.add(("roadmap", ctx, tk))
                db.add(
                    PronunciationPracticeItem(
                        kind="roadmap",
                        context_key=ctx,
                        text=text_val,
                        text_key=tk,
                        target_type=target_type,
                        ipa_us=ipa_us,
                        ipa_uk=ipa_uk,
                        hint=hint,
                        usage_count=0,
                    )
                )
                inserted += 1

        db.commit()
        total = (
            db.query(PronunciationPracticeItem)
            .filter(PronunciationPracticeItem.deleted_at.is_(None))
            .count()
        )
        print(
            f"Seeded {inserted} new pronunciation_practice_items (total active rows: {total})."
        )
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    seed_pronunciation_items()
