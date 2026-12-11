"""Minimal JavLibrary HTML fixtures for parser tests."""

from __future__ import annotations

MOVIE_HTML = """
<!DOCTYPE html>
<html><body>
<div id="video_title">
  <h3 class="post-title text">
    <a href="/cn/javtest001.html">SSNI-888 Sample Title</a>
  </h3>
</div>
<table id="video_jacket_info"><tr>
  <td>
    <div id="video_jacket">
      <img id="video_jacket_img"
           src="https://pics.dmm.co.jp/mono/movie/adult/ssni888/ssni888pl.jpg">
    </div>
  </td>
  <td>
    <div id="video_info">
      <div id="video_id" class="item"><table><tr>
        <td class="header">识别码:</td><td class="text">SSNI-888</td>
      </tr></table></div>
      <div id="video_date" class="item"><table><tr>
        <td class="header">发行日期:</td><td class="text">2020-10-19</td>
      </tr></table></div>
      <div id="video_length" class="item"><table><tr>
        <td class="header">长度:</td>
        <td><span class="text">160</span> 分钟</td>
      </tr></table></div>
      <div id="video_director" class="item"><table><tr>
        <td class="header">导演:</td><td class="text">Sample Director</td>
      </tr></table></div>
      <div id="video_maker" class="item"><table><tr>
        <td class="header">制作商:</td>
        <td class="text"><span class="maker">
          <a href="vl_maker.php?m=test">Sample Maker</a>
        </span></td>
      </tr></table></div>
      <div id="video_label" class="item"><table><tr>
        <td class="header">发行商:</td>
        <td class="text"><span class="label">
          <a href="vl_label.php?l=test">Sample Label</a>
        </span></td>
      </tr></table></div>
      <div id="video_review" class="item"><table><tr>
        <td class="header">使用者评价:</td>
        <td class="text"><span class="score">(7.80)</span></td>
      </tr></table></div>
      <div id="video_genres" class="item"><table><tr>
        <td class="header">类别:</td>
        <td class="text">
          <span class="genre"><a href="vl_genre.php?g=a">Tag A</a></span>
          <span class="genre"><a href="vl_genre.php?g=b">Tag B</a></span>
        </td>
      </tr></table></div>
      <div id="video_cast" class="item"><table><tr>
        <td class="header">演员:</td>
        <td class="text">
          <span class="cast"><a href="vl_star.php?s=a">Actress A</a></span>
          <span class="cast"><a href="vl_star.php?s=b">Actress B</a></span>
        </td>
      </tr></table></div>
    </div>
  </td>
</tr></table>
<div id="video_favorite_edit">
  <span id="subscribed"><a href="userswanted.php?v=javtest001">1349</a></span>
  <span id="watched"><a href="userswatched.php?v=javtest001">892</a></span>
  <span id="owned"><a href="usersowned.php?v=javtest001">1262</a></span>
</div>
<div class="previewthumbs">
  <a href="https://pics.dmm.co.jp/digital/video/ssni00888/ssni00888jp-1.jpg">
    <img src="https://pics.dmm.co.jp/digital/video/ssni00888/ssni00888-1.jpg">
  </a>
  <a href="https://pics.dmm.co.jp/digital/video/ssni00888/ssni00888jp-2.jpg">
    <img src="https://pics.dmm.co.jp/digital/video/ssni00888/ssni00888-2.jpg">
  </a>
</div>
</body></html>
"""

SEARCH_HTML = """
<!DOCTYPE html>
<html><body>
<div class="video" id="vid_javtest002">
  <a href="./javtest002.html" title="SSNI-888 Sample Blu-ray">
    <div class="id">SSNI-888</div>
    <div class="title">SSNI-888 Sample Blu-ray （ブルーレイディスク）</div>
  </a>
</div>
<div class="video" id="vid_javtest001">
  <a href="./javtest001.html" title="SSNI-888 Sample Title">
    <div class="id">SSNI-888</div>
    <div class="title">SSNI-888 Sample Title</div>
  </a>
</div>
</body></html>
"""

REVIEWS_HTML = """
<!DOCTYPE html>
<html><body>
<table id="review_101" class="review">
  <tr>
    <td class="info">
      <div class="rating7" title="7">&nbsp;</div>
      <div class="userid"><a href="user.php?u=alice">alice</a></div>
    </td>
    <td class="t"><textarea class="hidden">First review</textarea></td>
    <td class="scores"><table><tr>
      <td><span class="scoreup">11</span></td>
      <td><span class="scoredown">2</span></td>
    </tr></table></td>
  </tr>
  <tr><td class="date">2020-10-19 02:11:51</td></tr>
</table>
<table id="review_102" class="review">
  <tr>
    <td class="info">
      <div class="rating10" title="10">&nbsp;</div>
      <div class="userid"><a href="user.php?u=bob">bob</a></div>
    </td>
    <td class="t"><textarea class="hidden">Second review</textarea></td>
    <td class="scores"><table><tr>
      <td><span class="scoreup">3</span></td>
      <td><span class="scoredown">0</span></td>
    </tr></table></td>
  </tr>
  <tr><td class="date">2020-10-20 03:00:00</td></tr>
</table>
<table id="review_103" class="review">
  <tr>
    <td class="info">
      <div class="rating1" title="1">&nbsp;</div>
      <div class="userid"><a href="user.php?u=carol">carol</a></div>
    </td>
    <td class="t"><textarea class="hidden">Third review</textarea></td>
    <td class="scores"><table><tr>
      <td><span class="scoreup">0</span></td>
      <td><span class="scoredown">1</span></td>
    </tr></table></td>
  </tr>
  <tr><td class="date">2020-10-21 04:00:00</td></tr>
</table>
</body></html>
"""

COMMENTS_PAGE_1 = """
<!DOCTYPE html>
<html><body>
<table id="comment_201" class="comment">
  <tr>
    <td class="info">
      <div class="commentid">#201</div>
      <div class="userid"><a href="user.php?u=dave">dave</a></div>
    </td>
    <td class="t"><textarea class="hidden">Old comment one</textarea></td>
    <td class="scores"><table><tr>
      <td><span class="scoreup">4</span></td>
      <td><span class="scoredown">0</span></td>
    </tr></table></td>
  </tr>
  <tr><td class="date">2020-09-01 01:00:00</td></tr>
</table>
<table id="comment_202" class="comment">
  <tr>
    <td class="info">
      <div class="commentid">#202</div>
      <div class="userid"><a href="user.php?u=erin">erin</a></div>
    </td>
    <td class="t"><textarea class="hidden">[quote=someone]quoted[/quote]Hello [b]world[/b]</textarea></td>
    <td class="scores"><table><tr>
      <td><span class="scoreup">2</span></td>
      <td><span class="scoredown">1</span></td>
    </tr></table></td>
  </tr>
  <tr><td class="date">2020-09-02 02:00:00</td></tr>
</table>
<div class="page_selector">
  <span class="page current">1</span>
  <a class="page" href="/cn/videocomments.php?mode=2&v=javtest001&page=2">2</a>
</div>
</body></html>
"""

COMMENTS_PAGE_2 = """
<!DOCTYPE html>
<html><body>
<table id="comment_203" class="comment">
  <tr>
    <td class="info">
      <div class="commentid">#203</div>
      <div class="userid"><a href="user.php?u=frank">frank</a></div>
    </td>
    <td class="t"><textarea class="hidden">New comment one</textarea></td>
    <td class="scores"><table><tr>
      <td><span class="scoreup">8</span></td>
      <td><span class="scoredown">0</span></td>
    </tr></table></td>
  </tr>
  <tr><td class="date">2020-09-03 03:00:00</td></tr>
</table>
<table id="comment_204" class="comment">
  <tr>
    <td class="info">
      <div class="commentid">#204</div>
      <div class="userid"><a href="user.php?u=grace">grace</a></div>
    </td>
    <td class="t"><textarea class="hidden">New comment two</textarea></td>
    <td class="scores"><table><tr>
      <td><span class="scoreup">1</span></td>
      <td><span class="scoredown">0</span></td>
    </tr></table></td>
  </tr>
  <tr><td class="date">2020-09-04 04:00:00</td></tr>
</table>
<div class="page_selector">
  <a class="page" href="/cn/videocomments.php?mode=2&v=javtest001&page=1">1</a>
  <span class="page current">2</span>
</div>
</body></html>
"""
